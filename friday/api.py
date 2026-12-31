"""Local HTTP API + the data sources the app window reads through.

LocalSource calls into the in-process engine directly; RemoteSource talks to a
FRIDAY server (python main.py serve) over HTTP with a bearer token.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from .config import Config
from .db import DB
from .models import Market

# --------------------------------------------------------------------- sources

class LocalSource:
    """In-process source: the app window runs next to the live engine."""

    def __init__(self, cfg: Config, db: DB, engine, live: bool = True):
        self.cfg = cfg
        self.db = db
        self.engine = engine
        self.live = live
        self._exp_cache: tuple[float, dict] | None = None  # sentiment experiment, 60s TTL

    def snapshot(self) -> dict:
        from .digest import portfolio_text
        from .viewmodel import today_pnl

        positions = {}
        last_prices: dict[str, float] = {}
        for m in Market:
            b = self.engine.brokers.get(m)
            if b is None:
                continue
            positions[m.value] = {
                sym: {"qty": p.qty, "avg_price": p.avg_price,
                      "stop": getattr(b, "stops", {}).get(sym)}
                for sym, p in b.get_positions().items()}
            for sym, px in self.db.last_prices(m.value).items():
                last_prices[f"{m.value}:{sym}"] = px
        base = {
            "alive": self.live,
            "kill_switch": self.engine.kill_switch,
            "halted": self.engine.halted,
            "positions": positions,
            "last_prices": last_prices,
            "agents": {row["key"][len("agent:"):]: self.db.get_state_json(row["key"])
                       for row in self.db._query(
                           "SELECT key FROM state WHERE key LIKE 'agent:%'")
                       if row["key"].startswith("agent:")},
            "portfolio": portfolio_text(self.engine),
            "pnl_today": today_pnl(self.db),
            "orders": self.db.recent("orders", 20),
            "trades": self.db.recent("trades", 20),
            "alerts": [e for e in self.db.recent("events", 30) if e[2] in ("warn", "critical")],
            "paper": bool(getattr(self.cfg, "paper_trading", True)),
            "watching": "this PC",
        }
        # Pre-formatted UI dict shared by the app window and the browser
        # dashboard (tabs, market cards, sentiment bars, scoreboard). The
        # sentiment experiment joins every sentiment row with price history,
        # so it is cached for 60s; everything else is fresh on each poll.
        # A UI failure must never break the legacy snapshot keys above.
        try:
            import time

            from .viewmodel import build_ui, sentiment_experiment, ui_from_snapshot

            now = time.monotonic()
            if self._exp_cache is None or now - self._exp_cache[0] > 60:
                self._exp_cache = (now, sentiment_experiment(self.db))
            base["ui"] = build_ui(self.cfg, self.db, self.engine, base,
                                  experiment=self._exp_cache[1])
        except Exception:  # noqa: BLE001
            try:
                from .viewmodel import ui_from_snapshot

                base["ui"] = ui_from_snapshot(base)
            except Exception:  # noqa: BLE001, S110
                pass
        return base

    def command(self, text: str) -> str:
        return self._handle_command(text)

    def briefing(self) -> str:
        return build_briefing(self.db, self.engine)

    def why(self, text: str = "") -> str:
        return ("Ask me: status, positions, profit, alerts, kill switch, stop loss, "
                "progress, agents, brief me. Type a command here, or clap once for "
                "attention and then type it in the command box.")

    def _handle_command(self, text: str) -> str:
        text = text.strip().lower()
        if not text:
            return "Type a command like: status, positions, kill switch, resume."
        # Kill-switch OFF first: "unkill" and "kill switch off" both contain
        # "kill", so the ON branch below must never see them.
        if "unkill" in text or "kill switch off" in text or "turn off" in text \
                or ("kill" in text and "off" in text):
            self.engine.set_kill(False)
            return "Kill switch off."
        if "resume" in text:
            self.engine.resume()
            return "Risk halt cleared."
        if "kill" in text or "halt" in text:
            self.engine.set_kill(True)
            return "Kill switch ON. No new buys."
        if "brief" in text:  # "brief me" / "briefing" / "brief"
            return self.briefing()
        if "progress" in text:
            snap = self.snapshot()
            counts = snap.get("counts") or (snap.get("ui") or {}).get("counts") or {}
            n_orders = counts.get("orders", len(snap.get("orders", [])))
            n_trades = counts.get("trades", len(snap.get("trades", [])))
            return (f"Progress: {n_orders} orders logged, {n_trades} trades closed, "
                    f"kill switch {'ON' if snap.get('kill_switch') else 'off'}.")
        if "position" in text:
            return self.snapshot()["portfolio"]
        if "profit" in text or "pnl" in text:
            lines = []
            for m in Market:
                b = self.engine.brokers.get(m)
                if b:
                    lines.append(f"{m.value} today's P&L: {b.day_pnl():+.2f}")
            return "\n".join(lines) or "No brokers loaded."
        if "alert" in text:
            alerts = self.snapshot()["alerts"]
            if not alerts:
                return "No recent warnings or critical alerts. ✅"
            return "\n".join(f"- {str(e[1])[5:16].replace('T', ' ')} {e[2]}: "
                             f"{(str(e[3]).splitlines() or [''])[0][:120]}" for e in alerts)
        if "stop loss" in text or "stop-loss" in text:
            lines = []
            for m in Market:
                b = self.engine.brokers.get(m)
                if b:
                    for sym, stop in getattr(b, "stops", {}).items():
                        lines.append(f"{m.value} {sym}: {stop:.2f}")
            return "\n".join(lines) or "No open stops."
        if "status" in text or "hello" in text or "help" in text:
            snap = self.snapshot()
            state = "running" if snap["alive"] else "NOT running"
            kill = "ON" if snap["kill_switch"] else "off"
            halt = "YES" if snap["halted"] else "no"
            return (f"FRIDAY {state} | kill switch {kill} | halted {halt}\n\n"
                    + snap["portfolio"])
        if "agent" in text:  # "agents", "analysis agent", ...
            from .viewmodel import agents_rows

            rows = agents_rows(self.snapshot().get("agents") or {})
            if not rows:
                return "No agent run records yet."
            lines, last_group = [], ""
            for r in rows:  # grouped by market: India, US, UK, Crypto, shared
                if r["group"] != last_group:
                    last_group = r["group"]
                    lines.append(f"{last_group}:")
                detail = str(r.get("detail", ""))[:50]
                skip_txt = f", {r['skipped']} skipped" if r.get("skipped") else ""
                lines.append(f"  {r['name']}: {r['status']} ({r['runs']} runs{skip_txt}, {detail})")
            return "Agents (" + str(len(rows)) + "):\n" + "\n".join(lines)
        if "why" in text or "what can you" in text:
            return self.why()
        return ("I didn't catch that. Try: status, positions, profit, alerts, "
                "progress, agents, brief me, kill switch, resume.")


class RemoteSource:
    """Talks to a FRIDAY server (python main.py serve) over HTTP."""

    def __init__(self, server: str, token: str = ""):
        self.server = server.rstrip("/")
        self.token = token

    def _get(self, path: str, params: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = requests.get(f"{self.server}{path}", params=params, headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, payload: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = requests.post(f"{self.server}{path}", json=payload, headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def snapshot(self) -> dict:
        return self._get("/snapshot")

    def command(self, text: str) -> str:
        return self._post("/command", {"text": text}).get("reply", "")

    def briefing(self) -> str:
        return self._get("/briefing").get("briefing", "")

    def why(self, text: str = "") -> str:
        return self._get("/why").get("why", "")


def build_briefing(db: DB, engine) -> str:
    from .digest import portfolio_text

    kill = "ON" if engine.kill_switch else "off"
    halt = "YES" if engine.halted else "no"
    lines = [f"FRIDAY briefing — kill switch {kill}, risk halt {halt}.", "",
             portfolio_text(engine), ""]
    trades = db.all_trades()
    if trades:
        wins = sum(1 for t in trades if float(t[7]) > 0)
        lines.append(f"Closed trades: {len(trades)} (win rate {wins / len(trades) * 100:.0f}%).")
    else:
        lines.append("Closed trades: none yet.")
    return "\n".join(lines)


# --------------------------------------------------------------------- server

def make_server(cfg: Config, db: DB, engine, host: str, port: int, token: str = ""):
    source = LocalSource(cfg, db, engine)

    class Handler(BaseHTTPRequestHandler):
        def _auth_ok(self) -> bool:
            if not token:
                return True
            auth = self.headers.get("Authorization", "")
            return auth == f"Bearer {token}"

        def _json(self, payload, code=200):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html", "/dashboard"):
                # The browser dashboard page itself holds no data (it fetches
                # /snapshot, which stays token-protected below), so it can be
                # served openly; the page asks for the token if one is set.
                from .dashboard import render_page

                body = render_page(None, live=True).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._auth_ok():
                self._json({"error": "unauthorized"}, 401)
                return
            if path == "/snapshot":
                self._json(source.snapshot())
            elif path == "/briefing":
                self._json({"briefing": source.briefing()})
            elif path == "/why":
                self._json({"why": source.why()})
            elif path == "/health":
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._auth_ok():
                self._json({"error": "unauthorized"}, 401)
                return
            try:
                length = max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                self._json({"error": "bad content-length"}, 400)
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json({"error": "bad json"}, 400)
                return
            if not isinstance(payload, dict):
                self._json({"error": "json object expected"}, 400)
                return
            if self.path.split("?")[0] == "/command":
                self._json({"reply": source.command(payload.get("text", ""))})
            else:
                self._json({"error": "not found"}, 404)

        def log_message(self, *args):  # keep the console readable
            pass

    return ThreadingHTTPServer((host, port), Handler)


def serve_in_thread(server) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True, name="friday-api")
    t.start()
    return t
