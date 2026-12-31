"""The in-window assistant: answers typed commands and voice phrases."""

from __future__ import annotations

from datetime import UTC, datetime

from .viewmodel import agents_rows


def voice_phrases() -> dict[str, str]:
    """Wake phrase -> the command it runs. Typed commands always work too."""
    return {
        "status": "status",
        "agents": "agents",
        "analysis agent": "agents",
        "stop loss": "stop loss",
        "stop-loss": "stop loss",
        "positions": "positions",
        "profit": "profit",
        "alerts": "alerts",
        "progress": "progress",
        "kill switch": "kill switch",
        "kill switch on": "kill switch on",
        "kill switch off": "kill switch off",
        "resume": "resume",
        "brief me": "briefing",
        "briefing": "briefing",
    }


class Assistant:
    def __init__(self, snapshot_fn, command_fn, briefing_fn, why_fn,
                 briefed_until_getter, mark_briefed_fn):
        self.snapshot_fn = snapshot_fn
        self.command_fn = command_fn
        self.briefing_fn = briefing_fn
        self.why_fn = why_fn
        self._briefed_until_getter = briefed_until_getter
        self.mark_briefed = mark_briefed_fn

    def ask(self, text: str) -> str:
        text = (text or "").strip()
        if not text:
            return ""
        low = text.lower()

        if low in ("brief me", "briefing", "brief"):
            throttled = self._brief_throttle_message()
            if throttled:
                return throttled
            try:
                text = self.briefing_fn()
            except Exception as e:  # noqa: BLE001
                return f"Briefing failed: {e}"
            self.mark_briefed()
            return text

        if "agent" in low:  # "agents", "analysis agent", ...
            snap = self._safe_snapshot()
            if snap is None:
                return "The trading core is not reachable right now."
            rows = agents_rows(snap.get("agents") or {})
            if not rows:
                return "No agent run records yet."
            lines, last_group = [], ""
            for r in rows:  # grouped by market: India, US, UK, Crypto, shared
                if r["group"] != last_group:
                    last_group = r["group"]
                    lines.append(f"{last_group}:")
                lines.append(f"  {r['name']}: {r['status']} ({r['runs']} runs)")
            return "Agents:\n" + "\n".join(lines)

        if "progress" in low:
            snap = self._safe_snapshot()
            if snap is None:
                return "The trading core is not reachable right now."
            counts = snap.get("counts") or (snap.get("ui") or {}).get("counts") or {}
            n_orders = counts.get("orders", len(snap.get("orders", [])))
            n_trades = counts.get("trades", len(snap.get("trades", [])))
            return (f"Progress: {n_orders} orders logged, {n_trades} trades closed, "
                    f"kill switch {'ON' if snap.get('kill_switch') else 'off'}.")

        # phrase map first (voice), longest phrase wins so "kill switch off"
        # is not swallowed by the shorter "kill switch"
        phrases = voice_phrases()
        for phrase, command in sorted(phrases.items(), key=lambda kv: -len(kv[0])):
            if phrase in low:
                return self.command_fn(command)
        return self.command_fn(text)

    def _brief_throttle_message(self) -> str | None:
        """Rebuke text while the briefing throttle is active, else None.

        briefed_until (via the getter) is when the next full briefing is
        allowed again; empty or unparseable values never throttle.
        """
        try:
            raw = self._briefed_until_getter()
        except Exception:  # noqa: BLE001 -- a broken getter must not block briefings
            return None
        if not raw:
            return None
        try:
            until = datetime.fromisoformat(str(raw))
        except ValueError:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        remaining_s = (until - datetime.now(UTC)).total_seconds()
        if remaining_s <= 0:
            return None
        mins = max(1, round(remaining_s / 60))
        return f"Briefed recently — ask again in ~{mins} min."

    def _safe_snapshot(self) -> dict | None:
        try:
            return self.snapshot_fn()
        except Exception:  # noqa: BLE001
            return None
