import argparse
import logging
import os
import sys
import threading
import time as time_module
from datetime import UTC

from friday import __version__, autostart
from friday.agents.data_agent import DataAgent
from friday.agents.news import get_headlines
from friday.agents.research_agent import ResearchAgent
from friday.agents.signal_agent import SignalAgent, backtest, robust, sweep, yf_bars
from friday.alerts import DesktopChannel
from friday.analytics import render as analytics_render
from friday.api import make_server, serve_in_thread
from friday.brokers.paper import PaperBroker
from friday.config import load_config
from friday.core import start_core
from friday.db import DB, today_utc
from friday.digest import build_digest, portfolio_text
from friday.doctor import format_checks, run_checks
from friday.engine import Engine
from friday.heartbeat import is_alive
from friday.holidays import describe, next_closures
from friday.lab import default_configs, index_reference, lab
from friday.lock import SingleInstance
from friday.models import Market, OrderIntent, Side
from friday.notify import Notifier
from friday.power import allow_sleep, keep_awake
from friday.report import build_report
from friday.scheduler import is_open, next_open
from friday.sentiment_check import analyse, format_report, observations
from friday.watchlist import WATCHLIST, all_watch, yf_symbol


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return float(default)


def build():
    cfg = load_config()
    if not cfg.paper_trading:
        sys.exit("Live trading is NOT implemented in this build. Set PAPER_TRADING=true.")
    db = DB(cfg.db_path)
    channels = []
    if sys.platform == "win32" and cfg.desktop_alert_level != "off":
        channels.append(DesktopChannel(cfg.desktop_alert_level))
    notifier = Notifier(db, channels)
    brokers = {Market.IN: PaperBroker("in-sim", db, "Asia/Kolkata", market=Market.IN),
               Market.US: PaperBroker("us-sim", db, "America/New_York", market=Market.US),
               Market.CRYPTO: PaperBroker("crypto-sim", db, "UTC", market=Market.CRYPTO),
               Market.UK: PaperBroker("uk-sim", db, "Europe/London", market=Market.UK)}
    return cfg, db, notifier, Engine(cfg, db, brokers, notifier)


def announce_stop(notifier, how: str = "you pressed Ctrl + C"):
    """Clean shutdown message. Channels send synchronously so the final pop-up shows before we exit."""
    for ch in notifier.channels:
        if hasattr(ch, "background"):
            ch.background = False
    notifier.send("warn", f"FRIDAY stopped ({how}). Open paper positions keep their stop-losses "
                          "saved, but NOTHING is watching them until you start FRIDAY again.")
    print("\nFRIDAY stopped. Run `python main.py run` to start again; your positions are saved.")


def cmd_run(cfg, db, notifier, engine):
    import signal
    core = start_core(cfg, db, notifier, engine)
    if core is None:
        print("FRIDAY is already running in another window (or was started automatically). Close this one.")
        print("Two copies at once would double-trade and corrupt your saved positions.")
        return
    if keep_awake():
        print("Keeping this PC awake while FRIDAY runs (the screen can still turn off).")
    print("FRIDAY is running (paper mode). Press Ctrl + C to stop.")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        while core.thread.is_alive() and not stop.is_set():
            time_module.sleep(1)
        if stop.is_set():
            announce_stop(notifier, "FRIDAY received a stop signal")
        else:
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        announce_stop(notifier)
    finally:
        core.shutdown()
        allow_sleep()


def cmd_serve(cfg, db, notifier, engine):
    """Headless 24/7 mode for a server: the trading core plus the API the laptop app connects to."""
    import signal
    token = os.getenv("FRIDAY_API_TOKEN", "")
    host = os.getenv("FRIDAY_API_HOST", "127.0.0.1")
    try:
        port = int(os.getenv("FRIDAY_API_PORT", "8765"))
    except ValueError:
        print("FRIDAY_API_PORT must be a number (see .env.example).")
        return
    core = start_core(cfg, db, notifier, engine)
    if core is None:
        print("FRIDAY is already running here.")
        return
    try:
        server = make_server(cfg, db, engine, host, port, token)
    except ValueError as e:
        core.shutdown()
        print("Cannot start the API:", e)
        return
    serve_in_thread(server)
    print(f"FRIDAY server running (paper mode). API on {host}:{port}. Stop with Ctrl + C or `systemctl stop friday`.")
    print(f"Browser dashboard (live): http://{host}:{port}/ — open it in any browser on the network.")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    announce_stop(notifier)
    server.shutdown()
    core.shutdown()


def cmd_demo(cfg, db, notifier, engine):
    # Demo runs in a throwaway in-memory world so it never touches your real paper positions.
    db = DB(":memory:")
    notifier = Notifier(db)
    engine = Engine(cfg, db, {Market.IN: PaperBroker("demo-in", db, market=Market.IN),
                              Market.US: PaperBroker("demo-us", db, market=Market.US)}, notifier)

    def demo_intent(m, sym, side, q, p, sl=None):
        return OrderIntent(m, sym, side, q, p, sl, reason="demo")
    print("Both markets are checked by the same risk engine:\n")
    tests = [
        ("IN buy within limits", demo_intent(Market.IN, "RELIANCE", Side.BUY, 5, 2900, 2800)),
        ("US buy within limits", demo_intent(Market.US, "AAPL", Side.BUY, 2, 230, 222)),
        ("IN buy WITHOUT stop-loss", demo_intent(Market.IN, "TCS", Side.BUY, 1, 4000)),
        ("US buy too large", demo_intent(Market.US, "MSFT", Side.BUY, 10, 420, 400)),
    ]
    for label, intent in tests:
        d = engine.submit(intent)
        print(f"{label:28} -> {'APPROVED' if d.approved else 'REJECTED: ' + d.reason}")
    engine.set_kill(True)
    d = engine.submit(demo_intent(Market.IN, "INFY", Side.BUY, 5, 1500, 1450))
    print(f"{'buy while kill switch ON':28} -> {'APPROVED' if d.approved else 'REJECTED: ' + d.reason}")
    engine.set_kill(False)

    # Daily-loss halt: the held RELIANCE position drops sharply, pushing the
    # market's day P&L past its loss limit, so the next buy must be halted.
    db.record_prices("IN", {"RELIANCE": 2000.0})  # 2900 -> 2000 = big unrealised loss
    d = engine.submit(demo_intent(Market.IN, "TCS", Side.BUY, 5, 4000, 3900))
    print(f"{'buy after day loss limit hit':28} -> {'APPROVED' if d.approved else 'REJECTED: ' + d.reason}")
    print(f"{'  (engine halted: ' + str(engine.halted) + ')':28}")
    engine.resume()
    print(f"{'resume clears the halt':28} -> halted now {engine.halted}")


def cmd_prices(cfg, db, notifier, engine):
    watch = all_watch(cfg.watch_extra)
    data = DataAgent(db, engine.brokers, notifier, watchlist=watch, log_every_s=0, engine=engine)
    for m in Market:
        print(f"\n{m.value} (market open now: {is_open(m)})")
        got = data.run(m)
        for sym in watch[m]:
            print(f"  {sym:12} {got[sym]:>12.2f}" if sym in got else f"  {sym:12} (no data)")


def cmd_news(cfg, db, notifier, engine):
    for m in Market:
        for sym in WATCHLIST[m][:3]:
            print(f"\n{m.value} {sym}")
            try:
                for n in get_headlines(m, sym, 2):
                    print(f"  - {n['title']} ({n['publisher']})")
            except Exception as e:  # noqa: BLE001
                print("  (news unavailable:", e, ")")


def cmd_research(cfg, db, notifier, engine):
    agent = ResearchAgent(cfg, db, notifier)
    print('Scoring mode: offline (VADER, no key needed)')
    grand = {"bullish": 0, "bearish": 0, "neutral": 0}
    for m in Market:
        print(f"\n{m.value}")
        res = agent.run(m)
        local = {"bullish": 0, "bearish": 0, "neutral": 0}
        for sym in all_watch(cfg.watch_extra)[m]:
            r = res.get(sym)
            role = "" if sym in WATCHLIST[m] else " (watch only)"
            print(f"  {sym:11} {r['label']:8} {r['score']:+.2f}  {r['reason'][:70]}{role}" if r else f"  {sym:11} (failed){role}")
            if r:
                local[r["label"]] = local.get(r["label"], 0) + 1
        print(f"  -- {local['bullish']} bullish, {local['neutral']} neutral, "
              f"{local['bearish']} bearish")
        for k in grand:
            grand[k] += local.get(k, 0)
    print(f"\nOverall: {grand['bullish']} bullish, {grand['neutral']} neutral, "
          f"{grand['bearish']} bearish across all markets.")


def cmd_signals(cfg, db, notifier, engine):
    print("Running signal agent now on paper money (ignores market hours, for testing).")
    research = ResearchAgent(cfg, db, notifier)
    print("Refreshing sentiment first so the signals use fresh data...")
    for m in Market:
        research.run(m)
    agent = SignalAgent.from_config(cfg, db, engine)
    for m in Market:
        print(f"\n{m.value}")
        for r in agent.run(m):
            flag = "EXECUTED" if r["executed"] else ""
            print(f"  {r['symbol']:11} {r['action']:5} {flag:8} {r['reason']}")


def cmd_backtest(cfg, db, notifier, engine):
    print("Backtest: trend rule only (no sentiment history), 1 year of daily prices.")
    print(f"Includes assumed round-trip costs (India {cfg.cost_in_pct*100:.2f}%, US {cfg.cost_us_pct*100:.2f}%, "
          f"crypto {cfg.cost_crypto_pct*100:.2f}%, edit in .env); ignores income tax.\n")
    totals = []
    for m in Market:
        print(m.value)
        m_totals = []
        for sym in WATCHLIST[m]:
            try:
                r = backtest(yf_bars(yf_symbol(m, sym), "1y"), cfg.signal_stop_pct, cfg.signal_sma_days,
                             cfg.cost_for(m.value))
                print(f"  {sym:11} trades {r['trades']:>2}  wins {r['wins']:>2}  "
                      f"strategy {r['return_pct']:+6.1f}%  buy&hold {r['buy_hold_pct']:+6.1f}%")
                m_totals.append((r["return_pct"], r["buy_hold_pct"], r["trades"]))
            except Exception as e:  # noqa: BLE001
                print(f"  {sym:11} (no data: {str(e)[:50]})")
        if m_totals:
            n = len(m_totals)
            avg_strat = sum(t[0] for t in m_totals) / n
            avg_bh = sum(t[1] for t in m_totals) / n
            beats = sum(1 for t in m_totals if t[0] > t[1])
            avg_trades = sum(t[2] for t in m_totals) / n
            print(f"  -- {n} symbols: avg strategy {avg_strat:+.1f}%  avg buy&hold {avg_bh:+.1f}%  "
                  f"({beats} of {n} beat buy&hold, {avg_trades:.0f} trades avg)\n")
            totals.append((m.value, avg_strat, avg_bh, beats, n))
    if totals:
        print("OVERALL")
        for mv, avg_strat, avg_bh, beats, n in totals:
            verdict = "beat" if avg_strat > avg_bh else "underperformed"
            print(f"  {mv:6} avg strategy {avg_strat:+.1f}% vs buy&hold {avg_bh:+.1f}%  "
                  f"({beats}/{n} symbols {verdict} buy&hold)")
        print("A backtest is a cautious rule on past data, not a promise. Keep paper trading.")


def cmd_positions(cfg, db, notifier, engine):
    for m in Market:
        b = engine.brokers[m]
        pos = b.get_positions()
        print(f"\n{m.value}  today's P&L: {b.day_pnl():+.2f}")
        prices = db.last_prices(m.value)
        for sym, p in pos.items():
            stop = getattr(b, "stops", {}).get(sym)
            last = prices.get(sym)
            if last is not None:
                unreal = p.qty * (last - p.avg_price)
                last_s = f"{last:>10.2f}"
                unreal_s = f"  unrealised {unreal:+,.2f}"
            else:
                last_s = f"{'-':>10}"
                unreal_s = ""
            print(f"  {sym:11} qty {p.qty:>4}  avg {p.avg_price:>10.2f}  "
                  f"last {last_s}  stop {stop if stop else '-'}{unreal_s}")
        if not pos:
            print("  (no open positions)")


def cmd_sweep(cfg, db, notifier, engine):
    print("Strategy sweep: 2 years of daily prices, 10 stocks, trend rule only.")
    print("TRAIN = first 60% of history, TEST = last 40%, never used to choose settings.")
    print("A setting only QUALIFIES if it beats buy&hold in BOTH periods.\n")
    data = {}
    for m in Market:
        for sym in WATCHLIST[m]:
            try:
                data[f"{m.value}:{sym}"] = yf_bars(yf_symbol(m, sym), "2y")
            except Exception:  # noqa: BLE001, S110
                pass
    rows = sweep(data, cost_fn=lambda k: cfg.cost_for(k.split(":")[0]))
    if not rows:
        print("Not enough data.")
        return
    print(f"Assumed round-trip costs: India {cfg.cost_in_pct*100:.2f}%, US {cfg.cost_us_pct*100:.2f}%, "
          f"crypto {cfg.cost_crypto_pct*100:.2f}% (edit in .env)\n")
    print(f"{'avg':>4} {'stop':>5} | {'TRAIN strat':>11} {'buy&hold':>9} | {'TEST strat':>10} {'buy&hold':>9} | trades | beats both?")
    good = {id(r) for r in robust(rows)}
    for r in sorted(rows, key=lambda r: -r["train"]):
        st = f"{r['stop']*100:.0f}%" if r["stop"] else "none"
        print(f"{r['sma']:>4} {st:>5} | {r['train']:>+10.1f}% {r['train_bh']:>+8.1f}% | "
              f"{r['test']:>+9.1f}% {r['test_bh']:>+8.1f}% | {r['trades']:>5.0f}  | {'YES' if id(r) in good else 'no'}")
    print()
    if good:
        print(f"{len(good)} setting(s) beat buy&hold in BOTH periods. That is encouraging, not proof: keep paper trading.")
    else:
        print("NO setting beat buy&hold in both periods after costs. No evidence of an edge. Keep paper trading.")
        print("(In a falling market, any rule that sits in cash 'beats' holding, so one good period means little.)")


def cmd_alert_test(cfg, db, notifier, engine):
    if not notifier.channels:
        print("No pop-up channel is active (desktop pop-ups are Windows-only and "
              "DESKTOP_ALERT_LEVEL is not off). Alerts are still recorded in the database.")
        return
    for ch in notifier.channels:
        name = type(ch).__name__
        if hasattr(ch, "background"):
            ch.background = False        # run synchronously so errors are shown
        try:
            ch("critical", "FRIDAY test alert: if you can read this, alerts work.")
            print(f"{name}: sent")
        except Exception as e:  # noqa: BLE001
            print(f"{name}: FAILED ({type(e).__name__}: {str(e)[:150]})")


def format_orders(rows) -> list[str]:
    out = []
    for r in rows:   # id, ts, market, symbol, side, qty, price, stop, status, reason, broker_id, source
        when = str(r[1])[5:16].replace("T", " ")
        out.append(f"  {when}  {r[2]} {r[4].upper():4} {r[5]:>4} x {r[3]:<10} @ {r[6]:>9.2f}  "
                   f"{r[8]:<8} {str(r[9] or '')[:60]}")
    return out


def cmd_report(cfg, db, notifier, engine):
    db.backfill_trades()
    print(build_report(db.all_trades(), cfg.cost_for, portfolio_text(engine)))


def cmd_analytics(cfg, db, notifier, engine):
    days = int(OPTIONS.get("days", 30))
    print(analytics_render(cfg, db, engine, days))


def cmd_config(cfg, db, notifier, engine):
    """Show the effective configuration so you can verify .env is loaded."""
    print("FRIDAY configuration")
    print("=" * 44)
    print(f"paper trading: {'on' if cfg.paper_trading else 'OFF (live not implemented)'}")
    print(f"database: {cfg.db_path}")
    print(f"watch extra (prices+news, never traded): {'on' if cfg.watch_extra else 'off'}")
    print(f"FX: USDINR={cfg.usdinr:.2f}  GBPINR={cfg.gbpinr:.2f}  "
          f"global daily loss limit {cfg.global_daily_loss_inr:,.0f} INR")
    print(f"stop-loss max: {cfg.stop_loss_max_pct * 100:.0f}%")
    print("\nper-market limits and costs (native currency):")
    print(f"{'market':7} {'max position':>14} {'max open':>9} {'max daily loss':>15} {'cost':>8}")
    for m in Market:
        max_pos, max_open, max_loss = cfg.limits_for(m.value)
        print(f"{m.value:7} {max_pos:>14,.0f} {max_open:>9} {max_loss:>15,.0f} "
              f"{cfg.cost_for(m.value) * 100:>7.2f}%")
    print("\nsignal rules:")
    print(f"  SMA {cfg.signal_sma_days}d, stop {cfg.signal_stop_pct * 100:.0f}%, "
          f"buy sentiment >= {cfg.signal_buy_sentiment:.2f}, "
          f"min headlines {cfg.signal_min_headlines}")
    print("\nalert channels:")
    ch = []
    if cfg.desktop_alert_level != "off":
        ch.append("desktop pop-ups")
    print("  " + (", ".join(ch) if ch else "(none: alerts stay in the database)"))


def cmd_trades(cfg, db, notifier, engine):
    """Show recent closed trades with their P&L."""
    db.backfill_trades()
    rows = db.recent("trades", 20)
    print("FRIDAY closed trades (newest first)")
    print("=" * 44)
    if not rows:
        print("  (none yet)")
        return
    wins = sum(1 for r in rows if float(r[7]) > 0)
    print(f"  {len(rows)} shown, {wins} winners")
    print()
    for r in rows:
        # row: id, ts, market, symbol, qty, entry, exit, pnl, reason
        _id, ts, market, sym, qty, entry, exit, pnl, reason = r
        when = str(ts)[5:16].replace("T", " ")
        print(f"  {when}  {market:6} {sym:11} x{qty:<5}  entry {entry:>9.2f}  "
              f"exit {exit:>9.2f}  P&L {pnl:>+10.2f}  {str(reason)[:40]}")


def cmd_export(cfg, db, notifier, engine):
    """Export data to CSV: `export [trades|orders|positions|sentiment]`.

    Defaults to trades. Written to CSV files in the working directory so you
    can open them in Excel / pandas. Trade history is always preserved.
    """
    kind = (OPTIONS.get("export_kind") or "trades").strip().lower()
    if kind == "trades":
        rows = db.all_trades()
        cols = ["id", "ts", "market", "symbol", "qty", "entry", "exit", "pnl", "reason"]
        fname = "friday_trades.csv"
    elif kind == "orders":
        rows = db._query("SELECT * FROM orders ORDER BY id")
        cols = ["id", "ts", "market", "symbol", "side", "qty", "price", "stop_loss",
                "status", "reason", "broker_order_id", "source"]
        fname = "friday_orders.csv"
    elif kind == "sentiment":
        rows = db._query("SELECT * FROM sentiment ORDER BY id")
        cols = ["id", "ts", "market", "symbol", "score", "label", "reason", "n_headlines"]
        fname = "friday_sentiment.csv"
    elif kind == "positions":
        rows = []
        for m in Market:
            b = engine.brokers.get(m)
            if b is None:
                continue
            prices = db.last_prices(m.value)
            for sym, p in b.get_positions().items():
                last = prices.get(sym)
                rows.append((m.value, sym, p.qty, p.avg_price, last,
                             p.qty * (last - p.avg_price) if last else None,
                             getattr(b, "stops", {}).get(sym)))
        cols = ["market", "symbol", "qty", "avg_price", "last", "unrealised", "stop"]
        fname = "friday_positions.csv"
    else:
        print("Usage: python main.py export [trades|orders|sentiment|positions]")
        return
    import csv
    with open(fname, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] if not hasattr(r[c], "item") else r[c].item()
                        for c in range(len(cols))])
    print(f"Wrote {len(rows)} row(s) to {fname}")


def cmd_orders(cfg, db, notifier, engine):
    """Show recent orders (buys, sells and rejections) from the order log."""
    rows = db.recent("orders", 25)
    print("FRIDAY order log (newest first)")
    print("=" * 44)
    if not rows:
        print("  (no orders yet)")
        return
    filled = sum(1 for r in rows if str(r[8]).lower() == "filled")
    rej = sum(1 for r in rows if str(r[8]).lower() == "rejected")
    print(f"  {len(rows)} shown — {filled} filled, {rej} rejected")
    print()
    print("\n".join(format_orders(rows)))


def cmd_sentiment(cfg, db, notifier, engine):
    """Show recent sentiment readings recorded by the news agent."""
    rows = db.recent("sentiment", 25)
    print("FRIDAY sentiment readings (newest first)")
    print("=" * 44)
    if not rows:
        print("  (no sentiment data yet — the news agent runs during sessions)")
        return
    for r in rows:
        # row: id, ts, market, symbol, score, label, reason, n_headlines
        when = str(r[1])[5:16].replace("T", " ")
        bar = "+" * max(1, int(abs(float(r[4])) * 20))
        print(f"  {when}  {r[2]:6} {r[3]:11}  {float(r[4]):+.2f} "
              f"[{str(r[5])[:10]:10}] {bar}  ({r[7]} headlines)")
        print(f"           {str(r[6])[:80]}")


def cmd_logs(cfg, db, notifier, engine):
    """Show recent events from the log (all levels, not just alerts)."""
    rows = db.recent("events", 25)
    print("FRIDAY event log (newest first)")
    print("=" * 44)
    if not rows:
        print("  (no events logged yet)")
        return
    for r in rows:
        # row: id, ts, level, msg
        when = str(r[1])[5:16].replace("T", " ")
        print(f"  {when}  {r[2]:8} {(str(r[3]).splitlines() or [''])[0][:100]}")


def cmd_agents(cfg, db, notifier, engine):
    """Show scheduled agents grouped by market: India, US, UK, Crypto, then shared."""
    from friday.viewmodel import AGENT_GROUP_LABELS, AGENT_MARKET_ORDER, agent_market

    rows = db._query("SELECT key FROM state WHERE key LIKE 'agent:%'")
    if not rows:
        print("No agent run records yet. Run `python main.py run` or `python main.py demo`.")
        return
    grouped: dict[str, list[str]] = {code: [] for code in (*AGENT_MARKET_ORDER, "SHARED")}
    for r in rows:
        name = r["key"][len("agent:"):]
        grouped[agent_market(name)].append(name)
    print(f"FRIDAY agent status ({len(rows)} agents, last run each)")
    print("=" * 72)
    print(f"{'agent':22} {'state':9} {'runs':>5} {'errors':>6} {'skipped':>7} {'sec':>6}  detail")
    for code in (*AGENT_MARKET_ORDER, "SHARED"):
        names = sorted(grouped[code], key=str.casefold)
        if not names:
            continue
        print("-" * 72)
        print(f"{AGENT_GROUP_LABELS[code]} — {len(names)} agent(s)")
        for name in names:
            state = db.get_state_json(f"agent:{name}") or {}
            if not isinstance(state, dict):
                state = {}
            ok = state.get("ok", False)
            running = state.get("running", False)
            if running:
                st = "running"
            elif ok:
                st = "ok"
            else:
                st = "errors"
            runs = state.get("runs", 0)
            errors = state.get("errors", 0)
            skipped = state.get("skipped", 0)
            secs = state.get("seconds", 0.0)
            detail = str(state.get("detail", "") or "")[:40]
            print(f"{name:22} {st:9} {runs:>5} {errors:>6} {skipped:>7} {secs:>6.2f}  {detail}")


def cmd_scoreboard(cfg, db, notifier, engine):
    """Show the FRIDAY-vs-buy&hold scoreboard recorded by the scoreboard agent."""
    rows = db.scoreboard_rows(days=30)
    print("FRIDAY scoreboard (FRIDAY % of deployable capital vs equal-weight buy&hold)")
    print("=" * 52)
    if not rows:
        print("  (no scoreboard rows yet — the scoreboard agent runs hourly during sessions)")
        return
    print(f"{'day':12} {'market':7} {'FRIDAY':>10} {'buy&hold':>10} {'diff':>10}")
    for r in rows:
        day, market, friday, hold = r[0], r[1], float(r[2]), float(r[3])
        print(f"{str(day)[:10]:12} {market:7} {friday:>+9.2f}% {hold:>+9.2f}% "
              f"{friday - hold:>+9.2f}%")


def cmd_watchlist(cfg, db, notifier, engine):
    """Show the scan universe per market: traded tier and watch-only tier."""
    from friday.watchlist import WATCH_EXTRA, WATCHLIST
    print("FRIDAY scan universe")
    print("=" * 44)
    for m in Market:
        traded = WATCHLIST.get(m, [])
        watch = WATCH_EXTRA.get(m, [])
        print(f"\n{m.value} — {len(traded)} traded, {len(watch)} watch-only "
              f"({len(traded) + len(watch)} total)")
        print(f"  traded:     {', '.join(traded)}")
        if cfg.watch_extra:
            print(f"  watch-only: {', '.join(watch)}")
        else:
            print("  watch-only: (off — set WATCH_EXTRA=true in .env to enable)")


def cmd_lab(cfg, db, notifier, engine):
    watch = all_watch(cfg.watch_extra)
    n_stocks = sum(len(v) for v in watch.values())
    print(f"Strategy lab: 5 years of daily prices, {n_stocks} stocks, {len(default_configs())} rule variants, costs included.")
    print("TRAIN = first 60%, TEST = last 40%. A rule only counts if it beats buy&hold in BOTH.\n")
    data = {}
    for m in Market:
        for sym in watch[m]:
            try:
                data[f"{m.value}:{sym}"] = yf_bars(yf_symbol(m, sym), "5y")
            except Exception:  # noqa: BLE001, S110
                pass
    rows = lab(data, cost_fn=lambda k: cfg.cost_for(k.split(":")[0]))
    if not rows or rows[0]["stocks"] == 0:
        print("Not enough data.")
        return
    print(f"{'rule':<42}|{'TRAIN rule':>11}{'hold':>7} |{'TEST rule':>10}{'hold':>7} |{'TEST drawdown rule/hold':>25} |{'trades':>7} | beats both?")
    for r in sorted(rows, key=lambda r: -r["train"]):
        print(f"{r['name']:<42}|{r['train']:>+10.0f}%{r['train_bh']:>+6.0f}% |{r['test']:>+9.0f}%{r['test_bh']:>+6.0f}% |"
              f"{r['dd']:>14.0f}% /{r['bh_dd']:>4.0f}% |{r['trades']:>7.0f} | {'YES' if r['beats'] else 'no'}")
    print("\nFor reference, simply holding the whole index over the same two periods (no costs):")
    for label, ticker in (("Nifty 50 ", "^NSEI"), ("S&P 500  ", "^GSPC")):
        try:
            ref = index_reference(yf_bars(ticker, "5y"))
            print(f"  {label} train {ref['train']:+.0f}%   test {ref['test']:+.0f}%")
        except Exception:  # noqa: BLE001
            print(f"  {label} (data unavailable)")
    win = [r for r in rows if r["beats"]]
    print(f"\n{len(rows)} rules tested on {rows[0]['stocks']} stocks. Hold = equal-weight buy&hold of the same stocks.")
    if win:
        print(f"{len(win)} rule(s) beat holding in BOTH periods: " + "; ".join(r["name"] for r in win))
        print("With this many tries, some wins happen by luck alone. Treat them as ideas to paper-trade, not proof.")
    else:
        print("NO rule beat buy&hold in both periods after costs.")
        smooth = [r for r in rows if r["test"] > 0 and r["dd"] < r["bh_dd"] * 0.7]
        if smooth:
            print("Some rules cut the worst drawdown a lot while staying positive (a risk benefit, not a return benefit): "
                  + "; ".join(r["name"] for r in smooth[:3]))
        print("Honest reading: after costs, simply holding was hard to beat. Active trading may not be worth it here.")


def cmd_sentiment_check(cfg, db, notifier, engine):
    obs = observations(db.sentiment_rows(), db.first_price_rows())
    print(format_report(analyse(obs)))


def cmd_dashboard(cfg, db, notifier, engine):
    """Regenerate the standalone dashboard.html (open it in a browser, or run `app`)."""
    from friday.dashboard import write
    msg = write(cfg, db, engine)
    print(msg)
    print("Open dashboard.html in a browser. It auto-refreshes every 60s.")
    print("The live app window (python main.py app) is the primary dashboard.")


def cmd_digest(cfg, db, notifier, engine):
    report = build_digest(db, cfg, engine)
    if OPTIONS.get("digest_send"):
        if notifier.channels:
            notifier.send("warn", report, important=True)
            print("Weekly digest sent through alert channels.")
        else:
            print("No alert channels configured — printed below instead.")
            print(report)
    else:
        print(report)


def cmd_autostart(action: str) -> int:
    if sys.platform != "win32":
        print("Autostart is for Windows only.")
        return 1
    import os
    if action == "on":
        try:
            print("Autostart ON. FRIDAY will start (minimised) every time you log in to Windows.")
            print("File:", autostart.enable(os.path.dirname(os.path.abspath(__file__))))
            print("It restarts itself if it crashes. Turn off with: python main.py autostart off")
        except OSError as e:
            print("Could not enable:", e)
            return 1
    elif action == "off":
        print("Autostart OFF." if autostart.disable() else "Autostart was not on.")
    else:
        print("Autostart is", "ON" if autostart.is_enabled() else "off")
    return 0


OPTIONS: dict = {}


def cmd_app(cfg, db, notifier, engine):
    """The FRIDAY window: dashboard + agents + voice. Runs the trading core inside it unless a server does that."""
    import queue
    try:
        import tkinter as tk
    except ModuleNotFoundError:
        print("The FRIDAY app window needs tkinter, which is not installed here.")
        print("On Windows it ships with Python. On Linux install it with: sudo apt install python3-tk")
        return
    from friday.api import LocalSource, RemoteSource
    from friday.app import FridayApp
    from friday.appstate import AppState
    from friday.assistant import Assistant, voice_phrases
    from friday.voice import VoiceManager
    ui_lock = SingleInstance(cfg.db_path + ".app.lock")
    if not ui_lock.acquire():                      # two windows would also mean two microphones answering each other
        try:
            with open(cfg.db_path + ".summon", "w") as fh:
                fh.write("1")
        except OSError:
            pass
        print("The FRIDAY app is already open on this PC. Look for it in your taskbar; I've asked it to come to the front.")
        return
    server, core = OPTIONS.get("server") or os.getenv("FRIDAY_SERVER", ""), None
    if server:
        source = RemoteSource(server, os.getenv("FRIDAY_API_TOKEN", ""))
    else:
        core = start_core(cfg, db, notifier, engine)
        # 'live' must reflect whether FRIDAY is actually running globally, not
        # whether THIS window started the core. In watcher mode (another FRIDAY
        # holds the lock) the heartbeat tells the truth; otherwise this window's
        # own core is live. Otherwise the status bar falsely reads "NOT running".
        source = LocalSource(cfg, db, engine, live=core is not None or is_alive(db))
        if core is None:
            print("FRIDAY is already running in another window; this window just watches it.")
        elif keep_awake():
            print("Keeping this PC awake while FRIDAY runs.")
    state = AppState(os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "friday_app_state.json"))
    assistant = Assistant(source.snapshot, source.command, source.briefing, source.why,
                          lambda: state.briefed_until, state.mark_briefed)
    events = queue.Queue()
    voice = None
    if os.getenv("FRIDAY_VOICE", "on").lower() != "off":
        voice = VoiceManager(events, voice_phrases(), sensitivity=_env_float("CLAP_SENSITIVITY", 1.0),
                             device=os.getenv("CLAP_DEVICE", "").strip() or None, min_conf=_env_float("VOICE_MIN_CONFIDENCE", 0.5),
                             wake_conf=_env_float("VOICE_WAKE_CONFIDENCE", 0.6), min_crest=_env_float("CLAP_MIN_CREST", 4.0))

    def on_quit():
        ui_lock.release()
        if voice:
            voice.stop()
        if core:
            announce_stop(notifier, "you closed the FRIDAY app")
            core.shutdown()
        allow_sleep()

    try:
        root = tk.Tk()
    except tk.TclError as e:
        print("Cannot open a window here:", e)
        ui_lock.release()
        if core:
            core.shutdown()
        return
    app = FridayApp(root, source, assistant, voice, events, on_quit, minimized=bool(OPTIONS.get("minimized")), state=state,
                    summon_path=cfg.db_path + ".summon")
    if voice:
        voice.start()
    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.quit()


def cmd_clap_calibrate(cfg, db, notifier, engine):
    from friday.voice import calibrate
    calibrate()


def cmd_voice_test(cfg, db, notifier, engine):
    from friday.voice import selftest
    selftest()


def cmd_doctor(cfg, db, notifier, engine):
    print(format_checks(run_checks(cfg, db, engine)))


def cmd_kill(cfg, db, notifier, engine):
    """Turn the kill switch on: block all new buys until cleared."""
    if engine.kill_switch:
        print("Kill switch is already ON.")
        return
    engine.set_kill(True)
    print("Kill switch turned ON. No new buys will be placed until you clear it.")


def cmd_unkill(cfg, db, notifier, engine):
    """Turn the kill switch off."""
    if not engine.kill_switch:
        print("Kill switch is already off.")
        return
    engine.set_kill(False)
    print("Kill switch turned OFF. Trading may resume.")


def cmd_resume(cfg, db, notifier, engine):
    """Clear a risk halt (daily-loss limit) so buys can be submitted again."""
    if not engine.halted:
        print("No active risk halt — FRIDAY is not halted.")
        return
    engine.resume()
    print("Risk halt cleared. Buys are allowed again.")


def cmd_reset(cfg, db, notifier, engine):
    """Clear paper positions: `reset <market>` or `reset all`.

    Wipes the live paper bookkeeping (positions and stops) but keeps the trade
    and order history so analytics still works. Use this to start a fresh paper
    portfolio without deleting the database.
    """
    arg = OPTIONS.get("reset_target", "").strip().upper()
    if arg in ("", "ALL"):
        markets = list(Market)
        scope = "all markets"
    elif arg in ("IN", "US", "CRYPTO", "UK"):
        markets = [Market(arg)]
        scope = arg
    else:
        print("Usage: python main.py reset <IN|US|CRYPTO|UK|all>")
        print("Clears open paper positions (trade history is kept).")
        return
    print(f"Resetting paper positions in {scope}...")
    total = 0
    for m in markets:
        ok, msg = engine.clear_positions(m)
        print(f"  {msg}")
        if ok:
            total += 1
    print(f"Done. {total} market(s) reset. Trade history is preserved.")


def cmd_backup(cfg, db, notifier, engine):
    """Write a timestamped SQLite backup into backups/ (safe while running).

    Mirrors deploy/backup.sh: DB.backup_to uses the online-backup API
    into friday-YYYYMMDD-HHMMSS.db, pruning backups older than 14 days.
    Optional argument: destination directory (default: backups/).
    """
    dest_dir = OPTIONS.get("backup_dest") or "backups"
    out, pruned = db.backup_to(dest_dir)
    print(f"backup written: {out} ({os.path.getsize(out):,} bytes)"
          + (f", pruned {pruned} old backup(s)" if pruned else ""))


def cmd_restore(cfg, db, notifier, engine):
    """Restore the database from a backup: `restore <backup-file>`.

    A safety backup of the current database is written first (backups/
    next to the database file), so a mistaken restore stays reversible.
    Stop the running FRIDAY core before restoring: its in-memory engine
    state would otherwise be stale.
    """
    src = OPTIONS.get("restore_src", "").strip()
    if not src:
        print("Usage: python main.py restore <backup-file>")
        print("Example: python main.py restore backups/friday-20261231-030000.db")
        return
    if not os.path.isfile(src):
        print(f"restore failed: backup file not found: {src}")
        raise SystemExit(1)
    safety_dir = os.path.join(os.path.dirname(os.path.abspath(db.path)), "backups")
    try:
        safety, _pruned = db.backup_to(safety_dir)
    except Exception as e:  # never restore without a safety copy
        print(f"restore aborted: could not take a safety backup first ({e})")
        raise SystemExit(1) from e
    try:
        db.restore_from(src)
    except ValueError as e:
        print(f"restore failed: {e}")
        print(f"safety backup of the pre-restore database: {safety}")
        raise SystemExit(1) from e
    print(f"restored {src} (safety backup: {safety}; restart FRIDAY to use the restored state)")

def cmd_status(cfg, db, notifier, engine):
    print("kill switch:", "ON" if engine.kill_switch else "off", "| halted:", "YES" if engine.halted else "no")
    for m in Market:
        print(f"{m.value} market open now: {is_open(m)}")
    from datetime import datetime as _dt

    from friday.viewmodel import human_gap, today_pnl

    started = db.get_state("core_started")
    if started:
        try:
            start_dt = _dt.fromisoformat(str(started))
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=UTC)
            print(f"uptime: {human_gap((_dt.now(UTC) - start_dt).total_seconds())} (since {started})")
        except (ValueError, TypeError):
            pass
    stops = db.get_state_json("downtime_log", []) or []
    try:
        if isinstance(stops, list) and stops:
            last_stop = stops[-1] if isinstance(stops[-1], dict) else {}
            print(f"last downtime: {human_gap(float(last_stop.get('seconds', 0) or 0))} "
                  f"(stopped {last_stop.get('to', '?')}) · {len(stops)} recorded stop(s)")
    except (ValueError, TypeError):
        pass
    pnl = today_pnl(db)
    if pnl:
        parts = " · ".join(f"{m} {v['total']:+.2f}" for m, v in pnl.items())
        print(f"today P&L (recorded): {parts}")
    print()
    print(portfolio_text(engine))
    print("\nRecent orders (newest first):")
    rows = db.recent("orders", 10)
    print("\n".join(format_orders(rows)) if rows else "  (none yet)")
    print("\nRecent alerts:")
    for e in db.recent("events", 6):
        if e[2] in ("warn", "critical"):
            print(f"  {str(e[1])[5:16].replace('T', ' ')}  {e[2]:8} {(str(e[3]).splitlines() or [''])[0][:90]}")


def cmd_holidays(cfg, db, notifier, engine):
    """Show each market's next closures (holidays + weekends) and today's status."""
    print("FRIDAY market calendars")
    print("=" * 40)
    today = today_utc()
    for m in Market:
        print(f"\n{m.value} — today: {describe(m, today)}")
        closures = next_closures(m, today, 5)
        if closures:
            print("  next closures:")
            for d in closures:
                print(f"    {d.strftime('%a %d %b %Y')}  {describe(m, d)}")
        else:
            print("  (no upcoming closures)")


def cmd_markets(cfg, db, notifier, engine):
    """Show each market's live status and when it next opens."""
    from datetime import datetime
    now = datetime.now(UTC)
    print("FRIDAY market status")
    print("=" * 44)
    for m in Market:
        if m == Market.CRYPTO:
            print(f"\n{m.value} — open now (crypto trades 24/7)")
            continue
        op = is_open(m, now=now)
        status = "OPEN now" if op else "closed"
        nxt = next_open(m, now=now)
        if op:
            nxt_str = "—"
        elif nxt is not None:
            nxt_str = f"next opens {nxt.astimezone().strftime('%a %H:%M')}"
        else:
            nxt_str = "next opens (unknown)"
        print(f"\n{m.value} — {status}  |  {nxt_str}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)   # we handle missing Yahoo data ourselves; keep the log readable
    ap = argparse.ArgumentParser(prog="friday")
    ap.add_argument("--version", action="version", version=f"FRIDAY {__version__} (paper-only trading core)")
    ap.add_argument("cmd", choices=["run", "demo", "prices", "news", "research", "signals", "backtest", "positions", "sweep", "alert-test", "report", "analytics", "config", "trades", "markets", "scoreboard", "watchlist", "lab", "sentiment-check", "dashboard", "digest", "autostart", "doctor", "serve", "app", "voice-test", "clap-calibrate", "status", "holidays", "kill", "unkill", "resume", "reset", "export", "orders", "sentiment", "logs", "agents", "backup", "restore"])
    ap.add_argument("arg", nargs="?", help="for 'autostart': on | off | status | for 'reset': IN|US|CRYPTO|UK|all | for 'backup': dest dir | for 'restore': backup file")
    ap.add_argument("--minimized", action="store_true", help="app: start minimised, listening in the background")
    ap.add_argument("--server", default="", help="app: connect to a FRIDAY server, e.g. http://100.x.y.z:8765")
    ap.add_argument("--days", type=int, default=30, help="analytics: trade-journal window in days (default 30)")
    ap.add_argument("--send", action="store_true", help="digest: send the report through alert channels")
    a = ap.parse_args()
    OPTIONS.update(minimized=a.minimized, server=a.server, days=a.days,
                   reset_target=a.arg or "", export_kind=a.arg or "",
                   digest_send=a.send, backup_dest=a.arg or "", restore_src=a.arg or "")
    if a.cmd == "autostart":
        sys.exit(cmd_autostart(a.arg or "status"))
    cfg, db, notifier, engine = build()
    {"run": cmd_run, "demo": cmd_demo, "prices": cmd_prices, "news": cmd_news, "research": cmd_research, "signals": cmd_signals, "backtest": cmd_backtest, "positions": cmd_positions, "sweep": cmd_sweep, "alert-test": cmd_alert_test, "report": cmd_report, "lab": cmd_lab, "sentiment-check": cmd_sentiment_check, "dashboard": cmd_dashboard, "digest": cmd_digest, "doctor": cmd_doctor, "serve": cmd_serve, "app": cmd_app, "voice-test": cmd_voice_test, "clap-calibrate": cmd_clap_calibrate, "status": cmd_status,
     "kill": cmd_kill, "unkill": cmd_unkill,
     "resume": cmd_resume, "reset": cmd_reset, "analytics": cmd_analytics,
     "export": cmd_export,
     "orders": cmd_orders, "sentiment": cmd_sentiment, "logs": cmd_logs,
     "agents": cmd_agents, "backup": cmd_backup, "restore": cmd_restore,
     "holidays": cmd_holidays, "config": cmd_config, "trades": cmd_trades,
     "markets": cmd_markets, "scoreboard": cmd_scoreboard,
     "watchlist": cmd_watchlist}[a.cmd](cfg, db, notifier, engine)
