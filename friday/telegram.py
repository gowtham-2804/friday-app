"""Telegram bot: alert delivery plus phone control (/status /positions /kill /unkill /resume)."""

from __future__ import annotations

import threading

import requests

from .models import Market

_API = "https://api.telegram.org/bot{token}/{method}"
_LEVEL_ICON = {"info": "ℹ️", "warn": "⚠️", "critical": "🚨"}
_MAX_LEN = 3500  # Telegram message limit, minus a safety margin


class Telegram:
    """Thin wrapper over the Bot API."""

    def __init__(self, token: str, chat_id: str = ""):
        self.token = token
        self.chat_id = chat_id
        self._offset = 0

    def _call(self, method: str, payload: dict | None = None, timeout: float = 30) -> dict:
        r = requests.post(_API.format(token=self.token, method=method),
                          json=payload or {}, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("description", "telegram api error"))
        return data

    def updates(self, timeout: float = 0) -> list:
        payload = {"timeout": timeout}
        if self._offset:
            payload["offset"] = self._offset
        data = self._call("getUpdates", payload)
        out = data.get("result", [])
        for u in out:
            self._offset = u["update_id"] + 1
        return out

    def send(self, text: str) -> None:
        if not self.chat_id:
            return
        self._call("sendMessage", {"chat_id": self.chat_id, "text": text[:_MAX_LEN]})


class TelegramChannel:
    def __init__(self, tg: Telegram, background: bool = True):
        self.tg = tg
        self.background = background

    def __call__(self, level: str, msg: str) -> None:
        icon = _LEVEL_ICON.get(level, "📢")
        text = f"{icon} FRIDAY {level}\n{msg}"
        if self.background:
            threading.Thread(target=self._safe_send, args=(text,), daemon=True).start()
        else:
            self.tg.send(text)

    def _safe_send(self, text: str) -> None:
        try:
            self.tg.send(text)
        except Exception:
            pass  # already logged by the caller; never crash the core


def portfolio_text(engine) -> str:
    """Compact portfolio summary shared by /status and the terminal status command."""
    lines = []
    for m in Market:
        b = engine.brokers.get(m)
        if b is None:
            continue
        positions = b.get_positions()
        prices = engine.db.last_prices(m.value)
        total_unreal = 0.0
        lines.append(f"{m.value}: " + (f"{len(positions)} open" if positions else "no positions"))
        for sym, p in positions.items():
            stop = getattr(b, "stops", {}).get(sym)
            last = prices.get(sym)
            unreal = p.qty * (last - p.avg_price) if last is not None else None
            if unreal is None:
                unreal_s = ""
            else:
                total_unreal += unreal
                unreal_s = f"  unrealised {unreal:+.2f}"
            lines.append(f"  {sym:11} qty {p.qty:>6}  avg {p.avg_price:>10.2f}  "
                         f"stop {stop if stop else '-'}{unreal_s}")
        if positions and total_unreal:
            lines.append(f"  {m.value} unrealised total: {total_unreal:+.2f}")
    return "\n".join(lines) if lines else "(no brokers loaded)"


HELP_TEXT = (
    "FRIDAY commands:\n"
    "/status - kill switch, halt, portfolio\n"
    "/positions - open positions with stops\n"
    "/alerts - recent warnings and critical alerts\n"
    "/kill - stop all new buys\n"
    "/unkill - resume trading\n"
    "/resume - clear a risk halt\n"
    "/help - this message"
)


class CommandBot:
    """Polls for commands and answers them against the live engine."""

    def __init__(self, cfg, db, notifier, engine):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.engine = engine
        self.tg = Telegram(cfg.telegram_token, cfg.telegram_chat_id)

    def poll_once(self) -> int:
        """Handle any pending commands. Returns the number handled."""
        try:
            updates = self.tg.updates(timeout=0)
        except Exception as e:
            self.db.log("warn", f"telegram poll failed: {type(e).__name__}: {e}")
            return 0
        handled = 0
        for u in updates:
            msg = u.get("message") or {}
            text = (msg.get("text") or "").strip()
            if not text.startswith("/"):
                continue
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            if chat_id != str(self.cfg.telegram_chat_id or ""):
                continue
            cmd = text.split()[0].lower()
            reply = self._dispatch(cmd)
            if reply is not None:
                try:
                    self.tg.send(reply)
                except Exception as e:
                    self.db.log("warn", f"telegram send failed: {type(e).__name__}: {e}")
                handled += 1
        return handled

    def _dispatch(self, cmd: str):
        if cmd in ("/start", "/help"):
            return HELP_TEXT
        if cmd == "/status":
            return (f"kill switch: {'ON' if self.engine.kill_switch else 'off'} | "
                    f"halted: {'YES' if self.engine.halted else 'no'}\n\n" + portfolio_text(self.engine))
        if cmd == "/positions":
            return portfolio_text(self.engine)
        if cmd == "/alerts":
            alerts = [e for e in self.db.recent("events", 8) if e[2] in ("warn", "critical")]
            if not alerts:
                return "No recent warnings or critical alerts. ✅"
            return "Recent alerts:\n" + "\n".join(
                f"- {str(e[1])[5:16].replace('T', ' ')} {e[2]}: {(str(e[3]).splitlines() or [''])[0][:120]}"
                for e in alerts)
        if cmd == "/kill":
            self.engine.set_kill(True)
            self.notifier.send("critical", "FRIDAY kill switch turned ON from Telegram. No new buys.")
            return "Kill switch ON. No new buys until /unkill."
        if cmd == "/unkill":
            self.engine.set_kill(False)
            self.notifier.send("warn", "FRIDAY kill switch turned OFF from Telegram.")
            return "Kill switch off."
        if cmd == "/resume":
            self.engine.resume()
            return "Risk halt cleared."
        return None

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        stop_event = stop_event or threading.Event()
        while not stop_event.is_set():
            self.poll_once()
            stop_event.wait(5)
