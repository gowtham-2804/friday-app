"""The trading core: builds the job scheduler and runs it forever.

`python main.py run` calls start_core(); the returned Core owns the scheduler
thread and the single-instance lock. If FRIDAY is already running (lock held),
start_core returns None and the second window steps aside.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from .agents.data_agent import DataAgent
from .agents.research_agent import ResearchAgent
from .agents.signal_agent import SignalAgent
from .config import Config
from .db import DB, now_iso
from .digest import build_digest
from .heartbeat import ping
from .lock import SingleInstance
from .models import Market
from .notify import Notifier
from .scheduler import Job, Scheduler, is_open
from .telegram import CommandBot
from .watchlist import all_watch


def _recorder(db: DB, name: str):
    def _rec(meta: dict) -> None:
        db.set_state_json(f"agent:{name}", meta)

    return _rec


def _data_job(cfg, db, notifier, engine, market: Market):
    data_agent = DataAgent(db, engine.brokers, notifier, watchlist=all_watch(cfg.watch_extra),
                           engine=engine)

    def fn():
        if not is_open(market):
            return "market closed"
        got = data_agent.run(market)
        return f"{len(got)} prices"

    return Job(f"{market.value}-data", fn, 300.0, record=_recorder(db, f"{market.value}-data"))


def _research_job(cfg, db, notifier, market: Market):
    agent = ResearchAgent.from_config(cfg, db, notifier)

    def fn():
        if not is_open(market):
            return "market closed"
        res = agent.run(market)
        return f"{len(res)} stocks scored"

    return Job(f"{market.value}-research", fn, 86400.0, record=_recorder(db, f"{market.value}-research"))


def _signals_job(cfg, db, notifier, engine, market: Market):
    agent = SignalAgent.from_config(cfg, db, engine)

    def fn():
        if not is_open(market):
            return "market closed"
        decisions = agent.run(market)
        buys = sum(1 for d in decisions if d["action"] == "buy" and d["executed"])
        sells = sum(1 for d in decisions if d["action"] == "sell" and d["executed"])
        return f"{buys} buys, {sells} sells, {len(decisions)} stocks checked"

    return Job(f"{market.value}-signals", fn, 86400.0, record=_recorder(db, f"{market.value}-signals"))


def _heartbeat_job(cfg, db):
    def fn():
        ping(cfg, db)
        return "alive"

    return Job("heartbeat", fn, 300.0, record=_recorder(db, "heartbeat"))


def _core_alive_job(cfg, db):
    def fn():
        ping(cfg, db)
        db.set_state_json("agent:core-alive", {"ts": now_iso()})
        return ""

    return Job("core-alive", fn, 60.0, record=_recorder(db, "core-alive"))


def _risk_monitor_job(cfg, db, notifier, engine):
    def fn():
        for m in Market:
            broker = engine.brokers.get(m)
            if broker is not None and hasattr(broker, "mark_day"):
                try:
                    broker.mark_day()
                except Exception:
                    pass
        if engine.kill_switch:
            return "kill switch ON"
        if engine.halted:
            return "risk halted"
        return "limits OK"

    return Job("risk-monitor", fn, 30.0, record=_recorder(db, "risk-monitor"))


def _summary_job(cfg, db, notifier, engine, market: Market):
    """One day summary per market, sent once at (just after) the session close."""

    def fn():
        if is_open(market):
            return "market still open"
        day_key = f"summary:{market.value}:{date.today()}"
        if db.get_state(day_key):
            return "already summarised today"
        db.set_state(day_key, "1")
        broker = engine.brokers.get(market)
        lines = [f"{market.value} session summary — {date.today().isoformat()}"]
        if broker is not None:
            positions = broker.get_positions()
            lines.append(f"  day P&L: {broker.day_pnl():+.2f}")
            for sym, p in positions.items():
                lines.append(f"  open {sym} x{p.qty:g} @ {p.avg_price:.2f}")
        trades = db.trades_on(str(date.today()))
        if trades:
            for t in trades:
                lines.append(f"  closed {t[3]} x{t[4]} P&L {t[7]:+.2f} ({t[8]})")
        notifier.send("info", "\n".join(lines), important=True)
        return "summary sent"

    return Job(f"{market.value}-summary", fn, 1800.0, record=_recorder(db, f"{market.value}-summary"))


def _scoreboard_job(cfg, db, engine):
    """Daily FRIDAY-vs-hold scoreboard per market, written to the scoreboard table."""

    def fn():
        today = str(date.today())
        parts = []
        for m in Market:
            broker = engine.brokers.get(m)
            watch = all_watch(cfg.watch_extra)[m]
            prices_today = db._query(
                "SELECT symbol, price FROM prices WHERE market=? AND substr(ts,1,10)=? "
                "AND id=(SELECT MAX(id) FROM prices p2 WHERE p2.market=prices.market "
                "AND p2.symbol=prices.symbol)", (m.value, today))
            if not prices_today:
                continue
            first = {r["symbol"]: r["price"] for r in db._query(
                "SELECT symbol, price FROM prices WHERE market=? AND substr(ts,1,10)=? "
                "AND id=(SELECT MIN(id) FROM prices p2 WHERE p2.market=prices.market "
                "AND p2.symbol=prices.symbol)", (m.value, today))}
            hold = 0.0
            n = 0
            for sym, p in prices_today.items():
                base = first.get(sym)
                if base:
                    hold += (p - base) / base
                    n += 1
            hold_pct = (hold / n * 100) if n else 0.0
            day_pnl = broker.day_pnl() if broker else 0.0
            base_value = max(abs(day_pnl) / 0.01, 1.0) if abs(day_pnl) > 0 else 1.0
            friday_pct = (day_pnl / base_value * 100) if base_value else 0.0
            db.record_scoreboard(today, m.value, friday_pct, hold_pct)
            parts.append(f"{m.value}: FRIDAY {friday_pct:+.1f}% vs hold {hold_pct:+.1f}%")
        return " | ".join(parts)

    return Job("scoreboard", fn, 3600.0, record=_recorder(db, "scoreboard"))


def _digest_job(cfg, db, notifier, engine):
    def fn():
        if date.today().weekday() != 0:  # Mondays
            return "not Monday"
        notifier.send("warn", build_digest(db, cfg, engine))
        return "digest sent"

    return Job("weekly-digest", fn, 86400.0, record=_recorder(db, "weekly-digest"))


def _telegram_job(cfg, db, notifier, engine, bot: CommandBot):
    def fn():
        handled = bot.poll_once()
        return f"{handled} command(s)"

    return Job("telegram", fn, 10.0, record=_recorder(db, "telegram"))


def build_scheduler(cfg: Config, db: DB, notifier: Notifier, engine) -> Scheduler:
    sch = Scheduler()
    for m in Market:
        sch.add(_data_job(cfg, db, notifier, engine, m))
        sch.add(_research_job(cfg, db, notifier, m))
        sch.add(_signals_job(cfg, db, notifier, engine, m))
        sch.add(_summary_job(cfg, db, notifier, engine, m))
    sch.add(_heartbeat_job(cfg, db))
    sch.add(_core_alive_job(cfg, db))
    sch.add(_risk_monitor_job(cfg, db, notifier, engine))
    sch.add(_scoreboard_job(cfg, db, engine))
    sch.add(_digest_job(cfg, db, notifier, engine))
    if cfg.telegram_token and cfg.telegram_chat_id:
        sch.add(_telegram_job(cfg, db, notifier, engine, CommandBot(cfg, db, notifier, engine)))
    return sch


class Core:
    def __init__(self, cfg: Config, db: DB, notifier: Notifier, engine, scheduler: Scheduler,
                 lock: SingleInstance):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.engine = engine
        self.scheduler = scheduler
        self.lock = lock
        self.thread: threading.Thread | None = None
        self._stopped = False

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            self.scheduler.stop()
        except Exception:
            pass
        # downtime log: how long was the core up before this stop?
        try:
            self._record_downtime()
        except Exception:
            pass
        try:
            self.lock.release()
        except Exception:
            pass

    def _record_downtime(self) -> None:
        started = self.db.get_state("core_started")
        if not started:
            return
        try:
            start_dt = datetime.fromisoformat(started)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return
        log = self.db.get_state_json("downtime_log", []) or []
        if not isinstance(log, list):
            log = []
        log.append({"from": started, "to": now_iso(),
                    "seconds": (datetime.now(timezone.utc) - start_dt).total_seconds()})
        self.db.set_state_json("downtime_log", log)
        self.db.set_state("core_started", "")


def start_core(cfg: Config, db: DB, notifier: Notifier, engine) -> Core | None:
    lock = SingleInstance(cfg.db_path + ".lock")
    if not lock.acquire():
        return None  # another FRIDAY is already running here

    db.set_state("core_started", now_iso())
    db.set_state_json("agent:core-alive", {"running": True, "ts": now_iso()})

    scheduler = build_scheduler(cfg, db, notifier, engine)
    core = Core(cfg, db, notifier, engine, scheduler, lock)
    scheduler.start()  # starts the scheduler's own loop thread
    core.thread = scheduler._thread  # cmd_run waits on THIS thread staying alive

    notifier.send("info", "FRIDAY scheduler started")
    notifier.send("warn", "FRIDAY started (paper mode).")
    for m in Market:
        if is_open(m):
            notifier.send("info", f"{m.value} market open")
    if engine.kill_switch:
        notifier.send("critical", "FRIDAY started with the kill switch ON. No new buys.")
    if engine.halted:
        notifier.send("critical", "FRIDAY started with a risk halt active. Run: python main.py resume")
    ping(cfg, db)
    return core
