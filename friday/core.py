"""The trading core: builds the job scheduler and runs it forever.

`python main.py run` calls start_core(); the returned Core owns the scheduler
thread and the single-instance lock. If FRIDAY is already running (lock held),
start_core returns None and the second window steps aside.

Agent roster: 17 agents per market (data, news, research, signals, summary,
heartbeat, stop-monitor, price-check, trend-scan, sentiment-check, pnl-report,
position-audit, news-pulse, risk-scan, scoreboard, gap-report, research-digest)
plus shared agents (heartbeat, core-alive, risk-monitor, weekly-digest,
daily-backup) — 73 agents in total (4 markets).
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import UTC, date, datetime, timedelta

from .agents.data_agent import DataAgent
from .agents.news import _REGION, yf_news
from .agents.research_agent import ResearchAgent
from .agents.signal_agent import SignalAgent
from .config import Config
from .db import DB, now_iso, today_utc
from .digest import build_digest
from .heartbeat import ping
from .holidays import is_trading_day
from .lock import SingleInstance
from .models import Market
from .notify import Notifier
from .scheduler import Job, Scheduler, is_open
from .sentiment_check import analyse, observations
from .watchlist import WATCHLIST, all_watch, yf_symbol


def _recorder(db: DB, name: str):
    def _rec(meta: dict) -> None:
        # The scheduler reports per-run deltas (runs=1, errors=1/0,
        # skipped=1/0 for overlap-guarded ticks); add them onto the previously
        # persisted counters so the Agents tab and `python main.py agents`
        # show true cumulative totals that also survive a restart, instead of
        # resetting to 1 on every run.
        key = f"agent:{name}"
        prev = db.get_state_json(key) or {}
        merged = dict(prev)
        merged.update(meta)
        merged["runs"] = int(prev.get("runs", 0)) + int(meta.get("runs", 0))
        merged["errors"] = int(prev.get("errors", 0)) + int(meta.get("errors", 0))
        merged["skipped"] = int(prev.get("skipped", 0)) + int(meta.get("skipped", 0))
        if not meta.get("last_error"):
            merged["last_error"] = prev.get("last_error", "")
        db.set_state_json(key, merged)

    return _rec


def _market_job(name, fn, interval, db):
    return Job(f"{name}", fn, interval, record=_recorder(db, name))


def _trading_days(market: Market, start: date, end: date) -> list[str]:
    """Trading days between two dates: crypto trades every day, stocks skip
    weekends and market holidays."""
    days = []
    d = start
    while d <= end:
        if is_trading_day(market, d):
            days.append(d.isoformat())
        d += timedelta(days=1)
    return days


# Scan cadence: data/stop/price jobs every 30-60s, news/research/trend/
# pulse/audit every 5 min, signals every 10 min. Literally every second
# is not used: each data/news/signals pass makes per-symbol Yahoo calls
# (32 symbols/market), and hammering Yahoo every second would get the
# IP rate-limited/blocked, after which nothing scans at all.
# -------------------------------------------------------------------------- agents

def _data_job(cfg, db, notifier, engine, market: Market):
    data_agent = DataAgent(db, engine.brokers, notifier, watchlist=all_watch(cfg.watch_extra),
                           engine=engine)

    def fn():
        if not is_open(market):
            return "market closed"
        got = data_agent.run(market)
        return f"{len(got)} prices"

    return _market_job(f"{market.value}-data", fn, 60.0, db)


def _news_job(cfg, db, notifier, market: Market):
    """Collect headlines for every watched symbol; keep the top 3 per symbol in state."""

    def fn():
        if not is_open(market) and market != Market.CRYPTO:
            return "market closed"
        total = 0
        for sym in all_watch(cfg.watch_extra)[market]:
            try:
                headlines = yf_news(yf_symbol(market, sym), count=5, region=_REGION.get(market.value, "US"))
            except Exception:  # noqa: BLE001
                headlines = []
            top = [{"title": h["title"], "publisher": h["publisher"]} for h in headlines[:3]]
            if top:
                db.set_state_json(f"news:{market.value}:{sym}", top)
            total += len(top)
        return f"{total} headlines stored"

    return _market_job(f"{market.value}-news", fn, 300.0, db)


def _research_job(cfg, db, notifier, market: Market):
    agent = ResearchAgent(cfg, db, notifier)

    def fn():
        if not is_open(market):
            return "market closed"
        res = agent.run(market)
        return f"{len(res)} stocks scored"

    # Fast scanning: research re-scores every 5 min alongside the news
    # collector (was daily, then 30 min). The direct fetch plus the stored
    # -headlines fallback keeps sentiment rows flowing intraday.
    return _market_job(f"{market.value}-research", fn, 300.0, db)


def _signals_job(cfg, db, notifier, engine, market: Market):
    agent = SignalAgent.from_config(cfg, db, engine)

    def fn():
        if not is_open(market):
            return "market closed"
        decisions = agent.run(market)
        buys = sum(1 for d in decisions if d["action"] == "buy" and d["executed"])
        sells = sum(1 for d in decisions if d["action"] == "sell" and d["executed"])
        return f"{buys} buys, {sells} sells, {len(decisions)} stocks checked"

    # Every 10 min (was daily, then hourly): signals consume the
    # sentiment rows research writes every 5 min, so check often enough
    # that a fresh bullish score is acted on the same session.
    return _market_job(f"{market.value}-signals", fn, 600.0, db)


def _summary_job(cfg, db, notifier, engine, market: Market):
    """One day summary per market, sent once at (just after) the session close."""

    def fn():
        if is_open(market):
            return "market still open"
        today = today_utc()
        day_key = f"summary:{market.value}:{today}"
        if db.get_state(day_key):
            return "already summarised today"
        broker = engine.brokers.get(market)
        lines = [f"{market.value} session summary — {today.isoformat()}"]
        if broker is not None:
            positions = broker.get_positions()
            lines.append(f"  day P&L: {broker.day_pnl():+.2f}")
            for sym, p in positions.items():
                lines.append(f"  open {sym} x{p.qty:g} @ {p.avg_price:.2f}")
        trades = db.trades_on(str(today))
        if trades:
            for t in trades:
                lines.append(f"  closed {t[3]} x{t[4]} P&L {t[7]:+.2f} ({t[8]})")
        notifier.send("info", "\n".join(lines), important=True)
        db.set_state(day_key, "1")
        return "summary sent"

    return _market_job(f"{market.value}-summary", fn, 1800.0, db)


def _market_heartbeat_job(cfg, db, market: Market):
    """Per-market heartbeat: stamps whether the market is open and last price time."""

    def fn():
        st = "open" if is_open(market) else "closed"
        prices = db.last_prices(market.value)
        last_ts = db.get_state(f"last-price-ts:{market.value}")
        if prices and not last_ts:
            rows = db._query(
                "SELECT ts FROM prices WHERE market=? ORDER BY id DESC LIMIT 1", (market.value,))
            if rows:
                db.set_state(f"last-price-ts:{market.value}", rows[0]["ts"])
        return f"{st}, {len(prices)} prices tracked"

    return _market_job(f"{market.value}-heartbeat", fn, 300.0, db)


def _stop_monitor_job(cfg, db, notifier, engine, market: Market):
    """Dedicated stop-loss sweep every 30 seconds using the latest stored prices."""

    def fn():
        prices = db.last_prices(market.value)
        if not prices:
            return "no prices yet"
        hits = engine.check_stops(market, prices)
        return f"{hits} stop(s) hit" if hits else "no stops hit"

    return _market_job(f"{market.value}-stop-monitor", fn, 30.0, db)


def _price_check_job(cfg, db, notifier, market: Market):
    """Data quality: flags symbols whose last stored price is stale during the session.

    While the market is open, a stale set raises one deduped warn alert
    (keyed by the stale symbols, cleared on recovery) instead of silently
    sitting in the Agents detail until someone looks.
    """

    def fn():
        watch = all_watch(cfg.watch_extra)[market]
        prices = db.last_prices(market.value)
        if not prices:
            return "no prices yet"
        rows = db._query(
            "SELECT symbol, MAX(ts) AS last_ts FROM prices WHERE market=? "
            "GROUP BY symbol", (market.value,))
        fresh = stale = 0
        stale_syms = []
        cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
        for r in rows:
            sym = r["symbol"]
            if sym not in watch:
                continue
            if str(r["last_ts"]) >= cutoff:
                fresh += 1
            else:
                stale += 1
                stale_syms.append(sym)
        key = f"price-stale-alert:{market.value}"
        if stale and notifier is not None and is_open(market):
            sig = f"{stale}:{','.join(stale_syms)}"
            if db.get_state(key) != sig:
                db.set_state(key, sig)
                shown = ", ".join(stale_syms[:5]) + ("…" if len(stale_syms) > 5 else "")
                notifier.send("warn", f"{market.value} price check: {stale} watched symbol(s) "
                            f"stale >1h while market open ({shown})")
        elif not stale:
            db.set_state(key, "")
        return f"{fresh} fresh, {stale} stale"

    return _market_job(f"{market.value}-price-check", fn, 60.0, db)


def _trend_scan_job(cfg, db, notifier, engine, market: Market):
    """Refresh trend state (price vs long SMA) for traded symbols from stored prices."""

    def fn():
        up = down = unknown = 0
        for sym in WATCHLIST.get(market, []):
            hist = db.price_history(market.value, sym)
            closes = [p for _ts, p in hist]
            if len(closes) < max(cfg.signal_sma_days, 20):
                unknown += 1
                continue
            closes = closes[-cfg.signal_sma_days:]
            if closes[-1] > sum(closes) / len(closes):
                up += 1
            else:
                down += 1
        return f"{up} up, {down} down, {unknown} unknown"

    return _market_job(f"{market.value}-trend-scan", fn, 300.0, db)


def _sentiment_check_job(cfg, db, notifier, engine, market: Market):
    """Per-market progress of the sentiment experiment (does sentiment predict moves?)."""

    def fn():
        obs = [o for o in observations(db.sentiment_rows(), db.first_price_rows())
               if o["market"] == market.value]
        rep = analyse(obs)
        bull = rep["bullish"]
        bear = rep["bearish"]
        return (f"{rep['observations']} obs over {rep['days']}d, "
                f"bull {bull[0]}/{bull[0] + bull[1]}, bear {bear[0]}/{bear[0] + bear[1]}")

    return _market_job(f"{market.value}-sentiment-check", fn, 3600.0, db)


def _pnl_report_job(cfg, db, notifier, engine, market: Market):
    """Per-market P&L state: realized today + unrealised on open positions."""

    def fn():
        broker = engine.brokers.get(market)
        realized = sum(float(t[7]) for t in db.trades_on(str(today_utc()))
                       if t[2] == market.value)
        unreal = broker.day_pnl() if broker else 0.0
        day_pnl = realized + unreal
        db.set_state_json(f"pnl:{market.value}:{today_utc()}",
                          {"realized": realized, "unrealized": unreal, "total": day_pnl})
        return f"day P&L {day_pnl:+.2f} (realized {realized:+.2f})"

    return _market_job(f"{market.value}-pnl-report", fn, 600.0, db)


def _position_audit_job(cfg, db, notifier, engine, market: Market):
    """Audit open positions against the market's position-value and trade-count limits."""

    def fn():
        broker = engine.brokers.get(market)
        if broker is None:
            return "no broker"
        positions = broker.get_positions()
        max_pos, max_open, _max_loss = cfg.limits_for(market.value)
        value = sum(p.cost() for p in positions.values())
        return (f"{len(positions)} position(s), value {value:,.2f} "
                f"(limit {max_pos:,.2f}, open limit {max_open})")

    return _market_job(f"{market.value}-position-audit", fn, 300.0, db)


def _news_pulse_job(cfg, db, notifier, market: Market):
    """Top headlines digest: alerts only when the freshest set changes.

    Reads the headlines the news agent stores every 5 min (no extra Yahoo
    calls of its own) and dedupes against the last pulse sent — at the
    5-min cadence re-sending the same pulse every run spammed alerts.
    """

    def fn():
        headlines = []
        for sym in WATCHLIST.get(market, [])[:3]:
            stored = db.get_state_json(f"news:{market.value}:{sym}") or []
            headlines += [h for h in stored if isinstance(h, dict) and h.get("title")]
        if not headlines:
            return "no headlines"
        top_titles = [h["title"] for h in headlines[:5]]
        key = f"news-pulse:{market.value}"
        if db.get_state_json(key) == top_titles:
            return f"{len(headlines)} headlines (unchanged)"
        db.set_state_json(key, top_titles)
        top = "\n".join(f"- {h['title']} ({h.get('publisher', 'yahoo')})"
                        for h in headlines[:5])
        notifier.send("info", f"{market.value} news pulse:\n{top}")
        return f"{len(headlines)} headlines"

    return _market_job(f"{market.value}-news-pulse", fn, 300.0, db)


def _risk_scan_job(cfg, db, notifier, engine, market: Market):
    """Per-market risk status: kill switch, halt and day loss against the loss limit."""

    def fn():
        _max_pos, _max_open, max_loss = cfg.limits_for(market.value)
        broker = engine.brokers.get(market)
        realized = sum(float(t[7]) for t in db.trades_on(str(today_utc()))
                       if t[2] == market.value)
        unreal = broker.day_pnl() if broker else 0.0
        day_pnl = realized + unreal
        if engine.kill_switch:
            return "kill switch ON"
        if engine.halted:
            return "risk halted"
        if day_pnl <= -max_loss:
            return f"day loss {day_pnl:,.2f} over limit {max_loss:,.2f}"
        return "limits OK"

    return _market_job(f"{market.value}-risk-scan", fn, 120.0, db)


def _scoreboard_job(cfg, db, notifier, engine, market: Market):
    """Per-market FRIDAY-vs-hold scoreboard, written to the scoreboard table."""

    def fn():
        today = str(today_utc())
        prices_today = {r["symbol"]: r["price"] for r in db._query(
            "SELECT symbol, price FROM prices WHERE market=? AND substr(ts,1,10)=? "
            "AND id=(SELECT MAX(id) FROM prices p2 WHERE p2.market=prices.market "
            "AND p2.symbol=prices.symbol)", (market.value, today))}
        if not prices_today:
            return "no price data today"
        first = {r["symbol"]: r["price"] for r in db._query(
            "SELECT symbol, price FROM prices WHERE market=? AND substr(ts,1,10)=? "
            "AND id=(SELECT MIN(id) FROM prices p2 WHERE p2.market=prices.market "
            "AND p2.symbol=prices.symbol)", (market.value, today))}
        hold = 0.0
        n = 0
        for sym, p in prices_today.items():
            base = first.get(sym)
            if base:
                hold += (p - base) / base
                n += 1
        hold_pct = (hold / n * 100) if n else 0.0
        broker = engine.brokers.get(market)
        unreal = broker.day_pnl() if broker else 0.0
        realized = sum(float(t[7]) for t in db.trades_on(today)
                       if t[2] == market.value)
        day_pnl = realized + unreal
        # FRIDAY's return as a percentage of the capital it is allowed to
        # deploy in this market (max position value x max open positions,
        # both native-currency limits) — comparable in spirit to the
        # buy-and-hold % and, unlike a P&L-derived denominator, it does not
        # collapse to a constant +/-1% whatever the day's result was.
        max_pos, max_open, _max_loss = cfg.limits_for(market.value)
        capital = max_pos * max_open
        friday_pct = (day_pnl / capital * 100) if capital > 0 else 0.0
        db.record_scoreboard(today, market.value, friday_pct, hold_pct)
        return f"FRIDAY {friday_pct:+.1f}% vs hold {hold_pct:+.1f}%"

    return _market_job(f"{market.value}-scoreboard", fn, 3600.0, db)


def _gap_report_job(cfg, db, notifier, engine, market: Market):
    """Was FRIDAY running? Trading-day coverage with price data over the last 7 days."""

    def fn():
        today = today_utc()
        week_ago = today - timedelta(days=7)
        rows = db._query(
            "SELECT DISTINCT substr(ts,1,10) AS d FROM prices WHERE market=? AND ts >= ?",
            (market.value, week_ago.isoformat()))
        have = {r["d"] for r in rows}
        trading_days = _trading_days(market, week_ago, today)
        have_count = len(set(have) & set(trading_days))
        return f"{have_count} of {len(trading_days)} days with data"

    return _market_job(f"{market.value}-gap-report", fn, 86400.0, db)


def _research_digest_job(cfg, db, notifier, engine, market: Market):
    """Per-market sentiment snapshot: how many bullish/bearish/neutral calls stand."""

    def fn():
        rows = db._query(
            "SELECT label, COUNT(*) AS n FROM sentiment WHERE market=? GROUP BY label",
            (market.value,))
        counts = {r["label"]: r["n"] for r in rows}
        if not counts:
            return "no sentiment yet"
        detail = ", ".join(f"{label} {counts[label]}" for label in ("bullish", "neutral", "bearish")
                           if counts.get(label))
        return detail

    return _market_job(f"{market.value}-research-digest", fn, 86400.0, db)


# -------------------------------------------------------------------------- shared

def _heartbeat_job(cfg, db):
    def fn():
        ping(db)
        return "alive"

    return _market_job("heartbeat", fn, 300.0, db)


def _core_alive_job(cfg, db):
    def fn():
        ping(db)
        db.set_state_json("agent:core-alive", {"ts": now_iso()})
        return ""

    return _market_job("core-alive", fn, 60.0, db)


def _risk_monitor_job(cfg, db, notifier, engine):
    def fn():
        for m in Market:
            broker = engine.brokers.get(m)
            if broker is not None and hasattr(broker, "mark_day"):
                try:
                    broker.mark_day()
                except Exception:  # noqa: BLE001, S110
                    pass
        if engine.kill_switch:
            return "kill switch ON"
        if engine.halted:
            return "risk halted"
        return "limits OK"

    return _market_job("risk-monitor", fn, 30.0, db)


def _digest_job(cfg, db, notifier, engine):
    def fn():
        today = today_utc()
        if today.weekday() != 0:  # Mondays
            return "not Monday"
        day_key = f"weekly-digest:{today}"
        if db.get_state(day_key):
            return "already sent today"
        notifier.send("warn", build_digest(db, cfg, engine))
        db.set_state(day_key, "1")
        return "digest sent"

    return _market_job("weekly-digest", fn, 86400.0, db)


def _backup_job(cfg, db):
    """Daily automatic backup into <db dir>/backups (14-day pruning).

    The 86400s interval plus a 20h state guard means restarts do not spam
    backups: at most one per day. Manual `python main.py backup` always
    writes immediately. In-memory databases have nothing to back up.
    """
    def fn():
        if db.path == ":memory:":
            return "in-memory database, backup skipped"
        last_dt = None
        last = db.get_state("last_backup")
        if last:
            try:
                last_dt = datetime.fromisoformat(str(last))
            except ValueError:
                last_dt = None
        if last_dt is not None:
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=UTC)
            if (datetime.now(UTC) - last_dt).total_seconds() < 20 * 3600:
                return "daily backup recent, skipped"
        dest = os.path.join(os.path.dirname(os.path.abspath(db.path)), "backups")
        out, _pruned = db.backup_to(dest)
        db.set_state("last_backup", now_iso())
        return f"backup written: {out}"

    return _market_job("daily-backup", fn, 86400.0, db)


# -------------------------------------------------------------------------- assembly

def _market_agents(cfg, db, notifier, engine, market: Market) -> list[Job]:
    """The 17 per-market agents: data, news, research, signals, summary, heartbeat,
    stop-monitor, price-check, trend-scan, sentiment-check, pnl-report,
    position-audit, news-pulse, risk-scan, scoreboard, gap-report, research-digest."""
    return [
        _data_job(cfg, db, notifier, engine, market),
        _news_job(cfg, db, notifier, market),
        _research_job(cfg, db, notifier, market),
        _signals_job(cfg, db, notifier, engine, market),
        _summary_job(cfg, db, notifier, engine, market),
        _market_heartbeat_job(cfg, db, market),
        _stop_monitor_job(cfg, db, notifier, engine, market),
        _price_check_job(cfg, db, notifier, market),
        _trend_scan_job(cfg, db, notifier, engine, market),
        _sentiment_check_job(cfg, db, notifier, engine, market),
        _pnl_report_job(cfg, db, notifier, engine, market),
        _position_audit_job(cfg, db, notifier, engine, market),
        _news_pulse_job(cfg, db, notifier, market),
        _risk_scan_job(cfg, db, notifier, engine, market),
        _scoreboard_job(cfg, db, notifier, engine, market),
        _gap_report_job(cfg, db, notifier, engine, market),
        _research_digest_job(cfg, db, notifier, engine, market),
    ]


def _skip_alert(notifier: Notifier):
    """Overlap-skip warner wired into the scheduler: every 5th skipped tick
    for a job raises one warn alert (bounded noise if Yahoo hangs)."""
    def _alert(name: str, skipped: int) -> None:
        if skipped % 5 == 0:
            notifier.send("warn", f"agent {name}: {skipped} ticks skipped "
                        "(previous run still running each time)")

    return _alert


def build_scheduler(cfg: Config, db: DB, notifier: Notifier, engine) -> Scheduler:
    sch = Scheduler()
    for m in Market:
        sch.jobs.extend(_market_agents(cfg, db, notifier, engine, m))
    sch.add(_heartbeat_job(cfg, db))
    sch.add(_core_alive_job(cfg, db))
    sch.add(_risk_monitor_job(cfg, db, notifier, engine))
    sch.add(_digest_job(cfg, db, notifier, engine))
    sch.add(_backup_job(cfg, db))
    sch.on_skip = _skip_alert(notifier)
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
        except Exception as e:  # noqa: BLE001 -- shutdown must continue best-effort
            print(f"[friday] scheduler stop failed: {type(e).__name__}: {e}", file=sys.stderr)
        # downtime log: how long was the core up before this stop?
        try:
            self._record_downtime()
        except Exception as e:  # noqa: BLE001 -- shutdown must continue best-effort
            print(f"[friday] downtime log failed: {type(e).__name__}: {e}", file=sys.stderr)
        try:
            self.lock.release()
        except Exception as e:  # noqa: BLE001 -- shutdown must continue best-effort
            print(f"[friday] lock release failed: {type(e).__name__}: {e}", file=sys.stderr)

    def _record_downtime(self) -> None:
        started = self.db.get_state("core_started")
        if not started:
            return
        try:
            start_dt = datetime.fromisoformat(started)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return
        log = self.db.get_state_json("downtime_log", []) or []
        if not isinstance(log, list):
            log = []
        log.append({"from": started, "to": now_iso(),
                    "seconds": (datetime.now(UTC) - start_dt).total_seconds()})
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
    ping(db)
    return core
