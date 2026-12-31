"""FRIDAY core tests: risk engine, paper broker, storage, scheduler, analysis.

Runs offline (no network): synthetic data only.
"""

from datetime import UTC, datetime

import pandas as pd
import pytest

from friday.agents.signal_agent import backtest, robust, sweep
from friday.brokers.paper import PaperBroker
from friday.config import Config
from friday.db import DB
from friday.digest import build_digest, portfolio_text
from friday.engine import Engine
from friday.lab import default_configs, index_reference, lab
from friday.lock import SingleInstance
from friday.models import Market, OrderIntent, Side
from friday.notify import Notifier
from friday.scheduler import is_open
from friday.sentiment_check import analyse, format_report, observations


class StubNotifier(Notifier):
    def __init__(self, db):
        super().__init__(db, [])
        self.messages: list[tuple[str, str]] = []

    def send(self, level, msg, important=False):
        self.messages.append((level, msg))
        super().send(level, msg, important=important)


@pytest.fixture()
def cfg():
    return Config(paper_trading=True, usdinr=80.0, global_daily_loss_inr=5000.0,
                  stop_loss_max_pct=0.05,
                  in_max_position_value=50000, in_max_open_trades=5, in_max_daily_loss=3000,
                  us_max_position_value=500, us_max_open_trades=5, us_max_daily_loss=50,
                  crypto_max_position_value=100, crypto_max_open_trades=3, crypto_max_daily_loss=10)


@pytest.fixture()
def db():
    return DB(":memory:")


@pytest.fixture()
def engine(cfg, db):
    notifier = StubNotifier(db)
    brokers = {Market.IN: PaperBroker("test-in", db, market=Market.IN),
               Market.US: PaperBroker("test-us", db, market=Market.US),
               Market.CRYPTO: PaperBroker("test-crypto", db, market=Market.CRYPTO),
               Market.UK: PaperBroker("test-uk", db, market=Market.UK)}
    return Engine(cfg, db, brokers, notifier)


def intent(market=Market.IN, sym="RELIANCE", side=Side.BUY, qty=5, price=2900.0, stop=2800.0, **kw):
    return OrderIntent(market, sym, side, qty, price, stop, **kw)


# -------------------------------------------------------------------------- models

def test_market_values():
    assert [m.value for m in Market] == ["IN", "US", "CRYPTO", "UK"]


def test_config_limits_and_costs(cfg):
    assert cfg.limits_for("IN") == (50000.0, 5, 3000.0)
    assert cfg.limits_for("CRYPTO") == (100.0, 3, 10.0)
    assert cfg.limits_for("UK") == (400.0, 5, 30.0)
    assert cfg.cost_for("IN") == cfg.cost_in_pct
    assert cfg.cost_for("CRYPTO") == cfg.cost_crypto_pct
    assert cfg.cost_for("UK") == cfg.cost_uk_pct
    assert cfg.to_inr(1.0, "GBP") == cfg.gbpinr
    assert cfg.to_inr(1.0, "USD") == cfg.usdinr
    assert cfg.cost_for("US") == cfg.cost_us_pct
    assert cfg.to_inr(10.0) == 800.0


# -------------------------------------------------------------------------- engine

def test_buy_approved(engine):
    d = engine.submit(intent())
    assert d.approved, d.reason
    assert engine.brokers[Market.IN].get_positions()["RELIANCE"].qty == 5


def test_buy_without_stop_rejected(engine):
    d = engine.submit(intent(stop=None))
    assert not d.approved
    assert "stop-loss is mandatory" in d.reason


def test_buy_stop_too_wide_rejected(engine):
    d = engine.submit(intent(price=2900.0, stop=2500.0))  # 13.8% below
    assert not d.approved
    assert "wider than max" in d.reason


def test_buy_position_size_rejected(engine):
    d = engine.submit(intent(qty=100, price=2900.0, stop=2800.0))  # 290k > 50k
    assert not d.approved
    assert "position size above limit" in d.reason


def test_buy_max_open_trades_rejected(engine):
    for _i, sym in enumerate(["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]):
        assert engine.submit(intent(sym=sym, qty=1, price=1000, stop=950)).approved
    d = engine.submit(intent(sym="SUNPHARMA", qty=1, price=1000, stop=950))
    assert not d.approved
    assert "max open trades" in d.reason


def test_kill_switch_blocks_buys(engine):
    engine.set_kill(True)
    d = engine.submit(intent())
    assert not d.approved
    assert "kill switch is ON" in d.reason
    assert engine.kill_switch is True
    engine.set_kill(False)
    assert engine.submit(intent(sym="TCS")).approved


def test_halt_blocks_buys(engine):
    engine.halted = True
    d = engine.submit(intent())
    assert not d.approved
    assert "risk halt" in d.reason


def test_sell_without_position_rejected(engine):
    d = engine.submit(intent(side=Side.SELL, qty=5, stop=None))
    assert not d.approved
    assert "no position to sell" in d.reason


def test_sell_records_trade(engine, db):
    engine.submit(intent(qty=10, price=100.0, stop=95.0))
    d = engine.submit(intent(side=Side.SELL, qty=10, price=110.0, stop=None, reason="trend broke"))
    assert d.approved
    trades = db.all_trades()
    assert len(trades) == 1
    assert trades[0][7] == pytest.approx(10 * (110 - 100))
    assert "trend broke" in trades[0][8]


def test_check_stops_triggers_stopout(engine, db):
    engine.submit(intent(qty=10, price=100.0, stop=95.0))
    hits = engine.check_stops(Market.IN, {"RELIANCE": 89.0})
    assert hits == 1
    trades = db.all_trades()
    assert trades[0][8] == "stop-loss hit"
    assert trades[0][7] == pytest.approx(10 * (89 - 100))
    assert engine.brokers[Market.IN].get_positions() == {}


def test_daily_loss_halt_realized(cfg, db):
    notifier = StubNotifier(db)
    broker = PaperBroker("loss-in", db, market=Market.IN)
    engine = Engine(cfg, db, {Market.IN: broker}, notifier)
    # force a big realized loss today, then a buy should be rejected + halt raised
    db.record_trade("IN", "X", 1, 100.0, 50.0, -10000.0, "manual")
    d = engine.submit(intent(sym="RELIANCE"))
    assert not d.approved
    assert "daily loss limit" in d.reason
    assert engine.halted


def test_crypto_buy_uses_crypto_limits(engine):
    # crypto limit is 100 USD; 2 BTC at 80000 is way above it
    d = engine.submit(intent(market=Market.CRYPTO, sym="BTC-USD", qty=2, price=80000.0,
                             stop=76000.0))
    assert not d.approved
    assert "position size above limit" in d.reason
    d = engine.submit(intent(market=Market.CRYPTO, sym="BTC-USD", qty=1, price=80.0, stop=76.0))
    assert d.approved


# -------------------------------------------------------------------------- broker

def test_paper_broker_average_price(db):
    b = PaperBroker("avg-test", db)
    b.buy("X", 10, 100.0)
    b.buy("X", 10, 120.0)
    pos = b.get_positions()["X"]
    assert pos.qty == 20
    assert pos.avg_price == pytest.approx(110.0)


def test_paper_broker_persistence(db):
    b1 = PaperBroker("persist", db)
    b1.buy("X", 5, 100.0)
    b1.set_stop("X", 95.0)
    b2 = PaperBroker("persist", db)  # fresh instance, same db
    pos = b2.get_positions()["X"]
    assert pos.qty == 5 and pos.avg_price == 100.0
    assert b2.stops["X"] == 95.0


def test_paper_broker_sell_removes_position(db):
    b = PaperBroker("sell-test", db)
    b.buy("X", 5, 100.0)
    b.sell("X", 5, 110.0)
    assert b.get_positions() == {}
    assert b.realized == pytest.approx(50.0)


# -------------------------------------------------------------------------- db

def test_db_schema_and_recent(db):
    db.log("info", "hello")
    db.record_order("IN", "RELIANCE", "buy", 5, 2900.0, 2800.0, "filled", "demo")
    rows = db.recent("orders", 5)
    assert len(rows) == 1
    assert rows[0][3] == "RELIANCE"
    assert db.recent("events", 5)[0][3] == "hello"


def test_db_prices(db):
    db.record_prices("IN", {"RELIANCE": 2900.0, "TCS": 4000.0})
    last = db.last_prices("IN")
    assert last["RELIANCE"] == 2900.0
    assert last["TCS"] == 4000.0


def test_db_state_json(db):
    db.set_state_json("k", {"a": 1})
    assert db.get_state_json("k") == {"a": 1}
    assert db.get_state_json("missing", {"x": 0}) == {"x": 0}


def test_lock_single_instance(tmp_path):
    path = str(tmp_path / "x.lock")
    a = SingleInstance(path)
    b = SingleInstance(path)
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()


def test_db_cross_thread_writes(db):
    """Scheduler job threads share the connection; writes must not silently fail."""
    import threading

    errors = []

    def writer():
        try:
            db.set_state_json("thread-key", {"from": "thread"})
        except Exception as e:  # noqa: BLE001 # would fail with check_same_thread=True
            errors.append(e)

    t = threading.Thread(target=writer)
    t.start()
    t.join()
    assert not errors
    assert db.get_state_json("thread-key") == {"from": "thread"}


# -------------------------------------------------------------------------- scheduler

def test_crypto_is_always_open():
    assert is_open(Market.CRYPTO) is True


def test_stock_market_hours():
    sunday = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)  # 2026-12-27 is a Sunday
    assert is_open(Market.IN, sunday) is False
    saturday = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert is_open(Market.US, saturday) is False
    # a weekday mid-session: 2026-12-28 is a Monday
    monday_open = datetime(2026, 12, 28, 4, 0, tzinfo=UTC)   # 09:30 IST
    assert is_open(Market.IN, monday_open) is True
    monday_late = datetime(2026, 12, 28, 11, 0, tzinfo=UTC)  # 16:30 IST, closed
    assert is_open(Market.IN, monday_late) is False
    monday_et = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)   # 09:00 ET, pre-open
    assert is_open(Market.US, monday_et) is False
    monday_mid = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)  # 10:00 ET, open
    assert is_open(Market.US, monday_mid) is True


# -------------------------------------------------------------------------- sentiment

def test_sentiment_observations():
    sentiment_rows = [
        (1, "2026-12-24T09:00:00+00:00", "IN", "RELIANCE", 0.5, "bullish", "x", 4),
        (2, "2026-12-24T09:00:00+00:00", "IN", "TCS", -0.5, "bearish", "x", 4),
    ]
    first_price_rows = [
        ("2026-12-24", "IN", "RELIANCE", 100.0),
        ("2026-12-25", "IN", "RELIANCE", 105.0),
        ("2026-12-24", "IN", "TCS", 100.0),
        ("2026-12-25", "IN", "TCS", 95.0),
    ]
    obs = observations(sentiment_rows, first_price_rows)
    assert len(obs) == 2
    rep = analyse(obs)
    assert rep["observations"] == 2
    assert rep["bullish"] == (1, 0)   # bullish call, price rose -> right
    assert rep["bearish"] == (1, 0)   # bearish call, price fell -> right
    assert "TOO FEW" in format_report(rep)


# -------------------------------------------------------------------------- backtest

def _trending_bars(up: bool, days: int = 300) -> pd.DataFrame:
    prices = []
    price = 100.0
    for _i in range(days):
        price *= 1.0005 if up else 0.9995
        prices.append(price)
    return pd.DataFrame({"Close": prices})


def test_backtest_uptrend_profits():
    r = backtest(_trending_bars(True), stop_pct=0.03, sma_days=50, cost=0.001)
    assert r["trades"] >= 1
    assert r["return_pct"] > 0
    assert r["buy_hold_pct"] > 0


def test_backtest_downtrend_keeps_cash():
    r = backtest(_trending_bars(False), stop_pct=0.03, sma_days=50, cost=0.001)
    assert r["return_pct"] >= r["buy_hold_pct"]  # sitting in cash beats falling


def test_sweep_and_robust():
    data = {f"IN:S{i}": _trending_bars(True, 400) for i in range(3)}
    rows = sweep(data, cost_fn=lambda m: 0.002)
    assert rows
    assert all({"sma", "stop", "train", "test", "train_bh", "test_bh", "trades"} <= set(r) for r in rows)
    good = robust(rows)
    assert isinstance(good, list)


def test_lab_and_index_reference():
    data = {f"IN:S{i}": _trending_bars(True, 500) for i in range(2)}
    rows = lab(data, cost_fn=lambda m: 0.002)
    assert len(rows) == len(default_configs())
    assert rows[0]["stocks"] == 2
    assert index_reference(_trending_bars(True, 500))["train"] > 0


def test_lab_counts_trades():
    """The lab must report a real trade count, not always zero."""
    data = {"IN:UP": _trending_bars(True, 500)}  # uptrend -> rule should trade
    rows = lab(data, cost_fn=lambda m: 0.0)
    assert any(r["trades"] > 0 for r in rows), "expected at least one rule to record trades"


# -------------------------------------------------------------------------- extras

def test_portfolio_text(engine):
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    text = portfolio_text(engine)
    assert "IN:" in text and "RELIANCE" in text


def test_digest_runs(engine, cfg, db):
    db.record_prices("IN", {"RELIANCE": 2900.0})
    text = build_digest(db, cfg, engine)
    assert "FRIDAY weekly report" in text
    assert "CRYPTO" in text


def test_order_intent_value():
    i = OrderIntent(Market.CRYPTO, "BTC-USD", Side.BUY, 2, 50000.0, 48500.0)
    assert i.value == 100000.0
    assert str(i.side) == "buy"


def test_dashboard_write(cfg, db, engine, monkeypatch, tmp_path):
    from friday.dashboard import write

    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 105.0})
    monkeypatch.chdir(tmp_path)
    result = write(cfg, db, engine)
    assert "dashboard.html written" in result
    html = (tmp_path / "dashboard.html").read_text(encoding="utf-8")
    assert "RELIANCE" in html and "FRIDAY" in html


def test_ui_from_snapshot_photo_math():
    """The desk-photo numbers: above-stop=(price-stop)/price, money signed
    with the market currency (TCS +4.03% / +₹504.00, NVDA 2.83% / -$0.80)."""
    from friday.viewmodel import ui_from_snapshot

    snap = {
        "alive": True, "kill_switch": True, "halted": False,
        "watching": "this PC", "paper": True,
        "positions": {
            "IN": {"TCS": {"qty": 21, "avg_price": 2233.0, "stop": 2166.01}},
            "US": {"NVDA": {"qty": 2, "avg_price": 230.86, "stop": 223.93}},
        },
        "last_prices": {"IN:TCS": 2257.0, "US:NVDA": 230.46},
        "agents": {}, "orders": [], "trades": [], "alerts": [],
    }
    ui = ui_from_snapshot(snap)
    rows = {r["symbol"]: r for r in ui["positions"]}
    assert rows["TCS"]["above_stop_fmt"] == "4.03%"
    assert rows["TCS"]["unrealized_fmt"] == "+₹504.00"
    assert rows["TCS"]["up"] is True and rows["TCS"]["protected"] is True
    assert rows["NVDA"]["above_stop_fmt"] == "2.83%"
    assert rows["NVDA"]["unrealized_fmt"] == "-$0.80"
    assert rows["NVDA"]["up"] is False
    assert "2 open position(s), 2 protected by a stop-loss" in ui["summary"]
    assert "KILL SWITCH ON" in ui["summary"]
    # a market with no positions shows a signed zero on its card, not "-"
    assert next(m for m in ui["markets"] if m["code"] == "CRYPTO")["unrealized_fmt"] == "+$0.00"


def test_local_source_snapshot_has_ui(cfg, db, engine):
    """LocalSource.snapshot carries the shared ui dict (JSON-safe for HTTP)."""
    import json

    from friday.api import LocalSource

    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 105.0})
    db.set_state_json("agent:IN-data", {"ok": True, "runs": 3,
                                        "last_run": "2026-10-23T10:00:00+00:00", "detail": "ok"})
    snap = LocalSource(cfg, db, engine, live=True).snapshot()
    assert snap["watching"] == "this PC"
    assert snap["paper"] is True
    json.dumps(snap)  # must survive the wire to RemoteSource / the browser
    ui = snap["ui"]
    row = next(r for r in ui["positions"] if r["symbol"] == "RELIANCE")
    assert row["above_stop_fmt"] == "9.52%"       # (105-95)/105
    assert row["unrealized_fmt"] == "+₹25.00"     # 5 * (105-100)
    assert ui["agents"][0]["name"] == "IN-data"
    assert ui["agents_healthy"] == 1 and ui["agents_total"] == 1
    assert ui["sentiment_experiment"]["target"] == 30
    assert "sentiment_experiment" in ui
    in_card = next(m for m in ui["markets"] if m["code"] == "IN")
    assert in_card["label"] == "India (NSE)"
    assert in_card["n_positions"] == 1 and in_card["n_protected"] == 1
    assert ui["counts"]["trades"] == 0
    assert any(s["market"] == "IN" for s in ui["scoreboard"])


def test_dashboard_new_tabs_and_live_page(cfg, db, engine, monkeypatch, tmp_path):
    """Browser dashboard: desk tabs + positions table, and the live flavour."""
    from friday.dashboard import render_page, write

    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 105.0})
    monkeypatch.chdir(tmp_path)
    write(cfg, db, engine)
    html = (tmp_path / "dashboard.html").read_text(encoding="utf-8")
    for txt in ("<title>FRIDAY dashboard</title>", "RELIANCE", "Overview", "Agents",
                "Positions and stop-losses", "Scoreboard vs holding", "Alerts",
                "Sentiment experiment", "Bullish cases", "PAPER MODE"):
        assert txt in html, txt
    live = render_page(None, live=True)
    assert "/snapshot" in live and "/command" in live  # polls + command box


def test_server_serves_live_dashboard(cfg, db, engine):
    """GET / on the FRIDAY server returns the live dashboard page."""
    import http.client

    from friday.api import make_server, serve_in_thread

    srv = make_server(cfg, db, engine, "127.0.0.1", 0, "")
    serve_in_thread(srv)
    port = srv.server_address[1]
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "FRIDAY" in body and "Positions and stop-losses" in body
        conn.request("GET", "/snapshot")
        resp2 = conn.getresponse()
        assert resp2.status == 200
        assert '"ui"' in resp2.read().decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_app_scrollbar_uses_builtin_ttk_style():
    """Regression (Windows crash): a custom ttk style like
    'Dark.VerticalScrollbar' configured without a layout dies with
    'Layout Vertical.Dark.VerticalScrollbar not found' when a Scrollbar
    is created. The app must stick to the built-in Vertical.TScrollbar."""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "friday" / "app.py").read_text(encoding="utf-8")
    assert "Dark.VerticalScrollbar" not in src
    assert 'style.configure("Vertical.TScrollbar"' in src
    assert 'style="Vertical.TScrollbar"' in src


def test_local_source_snapshot(cfg, db, engine):
    """The API snapshot must survive agent-state rows in the database."""
    from friday.api import LocalSource

    db.set_state_json("agent:IN-data", {"ok": True, "runs": 5})
    db.set_state_json("agent:CRYPTO-data", {"ok": True, "runs": 1})
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 105.0})
    snap = LocalSource(cfg, db, engine, live=True).snapshot()
    assert snap["alive"] is True
    assert snap["agents"]["IN-data"]["runs"] == 5
    assert snap["agents"]["CRYPTO-data"]["ok"] is True
    assert snap["last_prices"]["IN:RELIANCE"] == 105.0
    assert snap["positions"]["IN"]["RELIANCE"]["stop"] == 95.0
    reply = LocalSource(cfg, db, engine, live=True).command("status")
    assert "kill switch off" in reply
    assert "agents" in LocalSource(cfg, db, engine, live=True).snapshot()


def test_snapshot_includes_trades(cfg, db, engine):
    """The snapshot must carry closed trades so the progress command works."""
    from friday.api import LocalSource

    # Close a trade so there is something to count.
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 89.0})  # stop hits -> stop-out sell
    engine.check_stops(Market.IN, {"RELIANCE": 89.0})

    snap = LocalSource(cfg, db, engine, live=True).snapshot()
    assert "trades" in snap
    assert len(snap["trades"]) == 1


def test_progress_command_counts_trades(cfg, db, engine):
    """The assistant 'progress' command must report the real closed-trade count."""
    from friday.api import LocalSource
    from friday.assistant import Assistant

    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 89.0})
    engine.check_stops(Market.IN, {"RELIANCE": 89.0})

    src = LocalSource(cfg, db, engine, live=True)
    asst = Assistant(src.snapshot, src.command, src.briefing, src.why,
                     lambda: "", lambda: None)
    reply = asst.ask("progress")
    assert "1 trades closed" in reply
    assert "1 orders logged" in reply or "2 orders logged" in reply


def test_config_command(cfg, db, engine, capsys):
    """The config command renders the effective limits, costs and FX."""
    import main
    main.cmd_config(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY configuration" in out
    assert "USDINR" in out and "GBPINR" in out
    for m in Market:
        assert m.value in out


def test_trades_command(cfg, db, engine, capsys):
    """The trades command lists closed trades with P&L."""
    import main
    # Close a trade via a stop-out.
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 89.0})
    engine.check_stops(Market.IN, {"RELIANCE": 89.0})
    main.cmd_trades(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY closed trades" in out
    assert "RELIANCE" in out
    assert "P&L" in out
    assert "0 winners" in out  # the stop-out above lost money


def test_next_open_crypto_and_stock():
    from datetime import datetime

    from friday.scheduler import next_open
    # Crypto is always open -> no next-open time.
    assert next_open(Market.CRYPTO) is None
    # A stock market always has a next open within a week.
    nxt = next_open(Market.US)
    assert nxt is not None
    assert nxt > datetime.now(UTC)


def test_markets_command(cfg, db, engine, capsys):
    """The markets command renders status for every market."""
    import main
    main.cmd_markets(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY market status" in out
    for m in Market:
        assert m.value in out
    assert "crypto trades 24/7" in out


def test_scoreboard_command(cfg, db, engine, capsys):
    """The scoreboard command renders recorded rows and an empty-state message."""
    import main
    # Empty state first.
    main.cmd_scoreboard(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY scoreboard" in out
    assert "no scoreboard rows yet" in out
    # With a recorded row.
    db.record_scoreboard("2026-12-27", "IN", 1.5, 0.5)
    main.cmd_scoreboard(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "2026-12-27" in out
    assert "IN" in out


def test_watchlist_command(cfg, db, engine, capsys):
    """The watchlist command shows traded and watch-only tiers per market."""
    import main
    main.cmd_watchlist(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY scan universe" in out
    for m in Market:
        assert m.value in out
    assert "traded:" in out


def test_positions_shows_unrealized(cfg, db, engine, capsys):
    """The positions command shows unrealised P&L against the last price."""
    import main
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 110.0})
    main.cmd_positions(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "RELIANCE" in out
    assert "unrealised +50.00" in out  # 5 x (110 - 100)


def test_analytics_days_option(cfg, db, engine, capsys):
    """The analytics command honours the --days journal window."""
    import main
    main.OPTIONS["days"] = 7
    try:
        main.cmd_analytics(cfg, db, None, engine)
        out = capsys.readouterr().out
        assert "TRADE JOURNAL (last 7d)" in out
    finally:
        main.OPTIONS["days"] = 30


# -------------------------------------------------------------------------- roster

from friday.core import build_scheduler
from friday.watchlist import WATCH_EXTRA, WATCHLIST, all_watch, yf_symbol


def test_scan_universe_coverage():
    """Every market scans a broad universe: 12 traded + 20 watch-only incl. small caps."""
    for m in Market:
        assert len(WATCHLIST[m]) == 12, f"{m.value} traded universe"
        assert len(WATCH_EXTRA[m]) == 20, f"{m.value} watch-only universe"
        assert len(set(WATCHLIST[m])) == 12
        assert len(set(WATCH_EXTRA[m])) == 20
        assert not set(WATCHLIST[m]) & set(WATCH_EXTRA[m]), "tiers must not overlap"
        assert all(s.strip() for s in WATCHLIST[m] + WATCH_EXTRA[m])


def test_all_watch_merge():
    watch = all_watch(True)
    for m in Market:
        assert len(watch[m]) == 32
    off = all_watch(False)
    for m in Market:
        assert off[m] == WATCHLIST[m]


def test_yf_symbol_mapping():
    assert yf_symbol(Market.IN, "RELIANCE") == "RELIANCE.NS"
    assert yf_symbol(Market.US, "AAPL") == "AAPL"
    assert yf_symbol(Market.CRYPTO, "BTC-USD") == "BTC-USD"
    assert yf_symbol(Market.UK, "BP") == "BP.L"


def _scheduler(cfg, db, engine):
    notifier = StubNotifier(db)
    return build_scheduler(cfg, db, notifier, engine), notifier


def test_agent_roster_size(cfg, db, engine):
    """17 agents per market across IN/US/CRYPTO/UK plus shared agents = 73 total."""
    sch, _ = _scheduler(cfg, db, engine)
    names = [j.name for j in sch.jobs]
    assert len(names) == len(set(names)), "agent names must be unique"
    assert 70 <= len(names) <= 80
    for m in Market:
        market_jobs = [n for n in names if n.startswith(f"{m.value}-")]
        assert len(market_jobs) == 17, f"{m.value} should have 17 agents, got {len(market_jobs)}"
    assert "heartbeat" in names and "core-alive" in names
    assert "risk-monitor" in names and "weekly-digest" in names and "daily-backup" in names


def test_new_agents_run_offline(cfg, db, engine):
    """Every non-network agent fn must run cleanly against a live in-memory engine."""
    sch, _ = _scheduler(cfg, db, engine)
    network_jobs = {"IN-data", "US-data", "CRYPTO-data", "UK-data",
                    "IN-research", "US-research", "CRYPTO-research", "UK-research",
                    "IN-signals", "US-signals", "CRYPTO-signals", "UK-signals",
                    "IN-news", "US-news", "CRYPTO-news", "UK-news",
                    "IN-news-pulse", "US-news-pulse", "CRYPTO-news-pulse", "UK-news-pulse"}
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 105.0, "TCS": 4000.0})
    db.record_sentiment("IN", "RELIANCE", 0.6, "bullish", "test", 4)
    for job in sch.jobs:
        if job.name in network_jobs:
            continue
        detail = job.fn()  # must not raise
        assert isinstance(detail, str)
        assert detail != "" or job.name == "core-alive"


def test_stop_monitor_hits_stop(cfg, db, engine):
    sch, _ = _scheduler(cfg, db, engine)
    engine.submit(intent(qty=10, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 89.0})
    job = next(j for j in sch.jobs if j.name == "IN-stop-monitor")
    assert "1 stop(s) hit" in job.fn()
    assert engine.brokers[Market.IN].get_positions() == {}


def test_position_audit_and_risk_scan(cfg, db, engine):
    sch, _ = _scheduler(cfg, db, engine)
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    audit = next(j for j in sch.jobs if j.name == "IN-position-audit")
    assert "1 position(s)" in audit.fn()
    risk = next(j for j in sch.jobs if j.name == "IN-risk-scan")
    assert "limits OK" in risk.fn()
    engine.set_kill(True)
    assert "kill switch ON" in risk.fn()
    engine.set_kill(False)


# -------------------------------------------------------------------------- UK market

def test_uk_watchlist():
    assert len(WATCHLIST[Market.UK]) == 12
    assert len(WATCH_EXTRA[Market.UK]) == 20
    for sym in WATCHLIST[Market.UK]:
        assert yf_symbol(Market.UK, sym).endswith(".L")
    watch = all_watch(True)
    assert len(watch[Market.UK]) == 32


def test_uk_session_hours():
    from friday.scheduler import _SESSIONS
    assert _SESSIONS[Market.UK] == ("08:00", "16:30", "Europe/London")
    # A weekday mid-session London time is open; a weekend is closed.
    import datetime as _dt
    tue_open = _dt.datetime(2026, 6, 2, 9, 0, tzinfo=_dt.UTC)  # 10:00 London
    assert is_open(Market.UK, now=tue_open)
    sat = _dt.datetime(2026, 6, 6, 9, 0, tzinfo=_dt.UTC)  # Saturday London
    assert not is_open(Market.UK, now=sat)


def test_uk_limits_and_cost(cfg):
    max_pos, max_open, max_loss = cfg.limits_for("UK")
    assert max_pos == 400.0 and max_open == 5 and max_loss == 30.0
    assert cfg.cost_for("UK") == cfg.cost_uk_pct


def test_uk_trading_via_engine(cfg, db, engine):
    """A UK order inside the limits must be approved and hold a UK position."""
    # 0.5 x 450 = 225 GBP, within the 400 GBP UK position limit.
    d = engine.submit(OrderIntent(Market.UK, "BP", Side.BUY, 0.5, 450.0, 430.0))
    assert d.approved, d.reason
    pos = engine.brokers[Market.UK].get_positions()
    assert "BP" in pos and pos["BP"].qty == 0.5


# -------------------------------------------------------------------------- analytics

def test_analytics_portfolio_and_journal(cfg, db, engine):
    from friday.analytics import portfolio_snapshot, render, trade_journal
    engine.submit(OrderIntent(Market.UK, "BP", Side.BUY, 0.5, 450.0, 430.0))
    db.record_prices("UK", {"BP": 460.0})
    snap = portfolio_snapshot(cfg, db, engine)
    assert snap["n_positions"] == 1
    assert snap["markets"][Market.UK]["value"] == pytest.approx(0.5 * 460.0)
    assert snap["total_unrealized"] == pytest.approx(0.5 * 10.0)

    db.record_trade("UK", "BP", 5, 450.0, 470.0, 100.0, "take profit")
    db.record_trade("US", "AAPL", 2, 230.0, 220.0, -20.0, "stop out")
    jr = trade_journal(cfg, db)
    assert jr["trades"] == 2 and jr["wins"] == 1 and jr["losses"] == 1
    assert jr["win_rate"] == pytest.approx(50.0)
    assert jr["total_pnl"] == pytest.approx(80.0)
    assert jr["per_market"]["UK"]["trades"] == 1
    assert jr["per_symbol"]["BP"]["wins"] == 1

    text = render(cfg, db, engine)
    for needle in ("PORTFOLIO", "TRADE JOURNAL", "VS BUY-AND-HOLD", "RISK STATUS", "UK"):
        assert needle in text


def test_analytics_risk_summary(cfg, db, engine):
    from friday.analytics import risk_summary
    engine.submit(OrderIntent(Market.UK, "BP", Side.BUY, 0.5, 450.0, 430.0))
    db.record_prices("UK", {"BP": 450.0})
    risks = risk_summary(cfg, db, engine)
    uk = next(r for r in risks if r["market"] == "UK")
    assert uk["positions"] == 1
    assert uk["position_value"] == pytest.approx(0.5 * 450.0)
    assert uk["max_position_value"] == 400.0
    assert uk["over_limit"] is False


# -------------------------------------------------------------------------- holidays

from datetime import date as _date

from friday.holidays import (
    easter_sunday,
    holidays_for,
    is_holiday,
    is_trading_day,
    next_closures,
)


def test_easter_sunday_known_dates():
    assert easter_sunday(2024) == _date(2024, 3, 31)
    assert easter_sunday(2025) == _date(2025, 4, 20)
    assert easter_sunday(2026) == _date(2026, 4, 5)


def test_us_fixed_holidays():
    h = holidays_for(Market.US, 2026)
    # 2026-07-04 is a Saturday -> observed Friday 2026-07-03.
    assert _date(2026, 7, 3) in h
    assert _date(2026, 7, 4) not in h        # the raw Saturday is a weekend, not a holiday row
    assert _date(2026, 12, 25) in h          # Christmas (Friday)
    assert _date(2026, 1, 1) in h            # New Year's Day


def test_us_movable_holidays():
    h = holidays_for(Market.US, 2026)
    assert _date(2026, 11, 26) in h          # Thanksgiving 2026 = 4th Thu Nov
    assert _date(2026, 4, 3) in h            # Good Friday 2026 (Easter 4/5)
    assert _date(2026, 1, 19) in h           # MLK 3rd Mon Jan


def test_uk_holidays():
    h = holidays_for(Market.UK, 2026)
    assert _date(2026, 12, 25) in h          # Christmas (Friday)
    # 2026-12-26 is Saturday -> Boxing Day substituted to Mon 2026-12-28.
    assert _date(2026, 12, 28) in h
    assert _date(2026, 4, 3) in h            # Good Friday
    assert _date(2026, 4, 6) in h            # Easter Monday


def test_in_holidays():
    h = holidays_for(Market.IN, 2026)
    assert _date(2026, 1, 26) in h           # Republic Day
    assert _date(2026, 8, 15) in h           # Independence Day
    assert _date(2026, 10, 2) in h           # Gandhi Jayanti


def test_crypto_has_no_holidays():
    assert holidays_for(Market.CRYPTO, 2026) == set()
    assert is_holiday(Market.CRYPTO, _date(2026, 7, 4)) is False
    # Crypto trades every day, even weekends and holidays.
    assert is_trading_day(Market.CRYPTO, _date(2026, 7, 4)) is True
    assert is_trading_day(Market.CRYPTO, _date(2026, 1, 1)) is True


def test_trading_day_logic():
    # A normal weekday that is not a holiday is a trading day.
    assert is_trading_day(Market.US, _date(2026, 6, 15)) is True   # Monday, no holiday
    # Weekend is not a trading day.
    assert is_trading_day(Market.US, _date(2026, 6, 20)) is False  # Saturday
    # A holiday weekday is not a trading day.
    assert is_trading_day(Market.US, _date(2026, 7, 3)) is False   # observed Independence Day


def test_scheduler_respects_holidays():
    # 2026-07-04 is Independence Day (Saturday, observed Fri 2026-07-03).
    # A weekday holiday should make the market closed during session hours.
    from datetime import datetime
    # 15:00 UTC = 11:00 EDT, comfortably inside the 09:30-16:00 US session.
    fri_session = datetime(2026, 7, 3, 15, 0, tzinfo=UTC)
    assert is_open(Market.US, now=fri_session) is False
    # A normal trading weekday at the same hour is open.
    mon_session = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
    assert is_open(Market.US, now=mon_session) is True


def test_next_closures():
    after = _date(2026, 6, 10)  # a Wednesday
    closures = next_closures(Market.US, after, 3)
    assert len(closures) == 3
    assert all(not is_trading_day(Market.US, d) for d in closures)
    assert closures[0] > after


# -------------------------------------------------------------------------- new commands

def test_profit_factor_with_wins_and_losses(cfg, db):
    """Profit factor is gross win / gross loss."""
    from friday import analytics
    db.record_trade("IN", "RELIANCE", 5, 2900, 2950, 250.0, "take profit")   # win
    db.record_trade("IN", "TCS", 5, 4000, 4100, 500.0, "take profit")       # win
    db.record_trade("IN", "INFY", 5, 1500, 1450, -250.0, "stop-loss hit")   # loss
    jr = analytics.trade_journal(cfg, db, since_days=30)
    assert jr["profit_factor"] == pytest.approx(750.0 / 250.0)  # 3.0
    assert jr["gross_win"] == pytest.approx(750.0)
    assert jr["gross_loss"] == pytest.approx(250.0)


def test_profit_factor_no_losses(cfg, db):
    """With no losing trades, profit factor is None (displayed as inf)."""
    from friday import analytics
    db.record_trade("IN", "RELIANCE", 5, 2900, 2950, 250.0, "take profit")
    jr = analytics.trade_journal(cfg, db, since_days=30)
    assert jr["profit_factor"] is None


def test_profit_factor_rendered(cfg, db, engine):
    """The analytics report prints the profit factor line."""
    from friday import analytics
    db.record_trade("IN", "RELIANCE", 5, 2900, 2950, 250.0, "take profit")
    db.record_trade("IN", "INFY", 5, 1500, 1450, -250.0, "stop-loss hit")
    out = analytics.render(cfg, db, engine, 30)
    assert "profit factor: 1.00" in out


def test_orders_command(cfg, db, engine, capsys):
    """The orders command lists logged orders and a summary count."""
    import main
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    engine.submit(intent(sym="TCS", qty=1, price=4000.0))  # no stop -> rejected
    main.cmd_orders(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY order log" in out
    assert "1 filled" in out and "1 rejected" in out
    assert "RELIANCE" in out and "TCS" in out


def test_sentiment_command(cfg, db, engine, capsys):
    """The sentiment command lists recorded readings."""
    import main
    db.record_sentiment("IN", "RELIANCE", 0.6, "positive", "good news", 4)
    main.cmd_sentiment(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY sentiment readings" in out
    assert "RELIANCE" in out
    assert "positive" in out


def test_sentiment_command_empty(cfg, db, engine, capsys):
    """The sentiment command shows a helpful empty state."""
    import main
    main.cmd_sentiment(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "no sentiment data yet" in out


def test_logs_command(cfg, db, engine, capsys):
    """The logs command lists recorded events."""
    import main
    db.log("info", "a normal event")
    db.log("critical", "a critical event")
    main.cmd_logs(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY event log" in out
    assert "a normal event" in out
    assert "a critical event" in out


def test_kill_unkill_resume_print_confirmation(cfg, db, engine, capsys):
    """kill/unkill/resume print console confirmation and are idempotent."""
    import main
    main.cmd_kill(cfg, db, None, engine)
    assert engine.kill_switch is True
    main.cmd_kill(cfg, db, None, engine)  # idempotent
    out = capsys.readouterr().out
    assert "Kill switch turned ON" in out and "already ON" in out

    main.cmd_unkill(cfg, db, None, engine)
    assert engine.kill_switch is False
    main.cmd_unkill(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "turned OFF" in out and "already off" in out

    # resume with no active halt reports that nothing needs clearing.
    main.cmd_resume(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "not halted" in out


def test_agents_command(cfg, db, engine, capsys):
    """The agents command lists scheduled agent run metadata."""
    import main
    db.set_state_json("agent:in-data", {"running": False, "ok": True, "runs": 42,
                                        "errors": 0, "seconds": 1.2, "detail": "12 prices"})
    db.set_state_json("agent:in-signals", {"running": False, "ok": False, "runs": 10,
                                           "errors": 2, "seconds": 0.5, "detail": "buys 1"})
    main.cmd_agents(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY agent status" in out
    assert "in-data" in out and "in-signals" in out
    assert "errors" in out  # the errors column header


def test_agents_command_empty(cfg, db, engine, capsys):
    """The agents command shows a helpful empty state."""
    import main
    main.cmd_agents(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "No agent run records yet" in out


def test_portfolio_text_includes_unrealized(cfg, db, engine):
    """portfolio_text shows unrealized P&L against the last price and a total."""
    from friday.digest import portfolio_text
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    db.record_prices("IN", {"RELIANCE": 110.0})
    text = portfolio_text(engine)
    assert "RELIANCE" in text
    assert "unrealised +50.00" in text  # 5 x (110 - 100)
    assert "unrealised total: +50.00" in text


def test_portfolio_text_no_prices(cfg, db, engine):
    """portfolio_text omits unrealized P&L when no price is stored."""
    from friday.digest import portfolio_text
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    text = portfolio_text(engine)
    assert "RELIANCE" in text
    assert "unrealised" not in text


# -------------------------------------------------------------------------- reset / export / halt

def test_engine_clear_positions(cfg, db, engine):
    """clear_positions wipes live paper positions but keeps trade history."""
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    assert engine.open_position_count(Market.IN) == 1
    ok, msg = engine.clear_positions(Market.IN)
    assert ok is True
    assert "1 position" in msg
    assert engine.open_position_count(Market.IN) == 0


def test_reset_command(cfg, db, engine, capsys):
    """The reset command clears positions for a market."""
    import main
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    main.OPTIONS["reset_target"] = "IN"
    try:
        main.cmd_reset(cfg, db, None, engine)
    finally:
        main.OPTIONS["reset_target"] = ""
    out = capsys.readouterr().out
    assert "Resetting paper positions in IN" in out
    assert engine.open_position_count(Market.IN) == 0


def test_reset_command_bad_target(cfg, db, engine, capsys):
    """The reset command rejects an unknown market."""
    import main
    main.OPTIONS["reset_target"] = "XX"
    try:
        main.cmd_reset(cfg, db, None, engine)
    finally:
        main.OPTIONS["reset_target"] = ""
    out = capsys.readouterr().out
    assert "Usage" in out


def test_export_trades(cfg, db, engine, tmp_path, monkeypatch):
    """The export command writes a CSV of trades."""
    import main
    db.record_trade("IN", "RELIANCE", 5, 2900, 2950, 250.0, "take profit")
    monkeypatch.chdir(tmp_path)
    main.OPTIONS["export_kind"] = "trades"
    try:
        main.cmd_export(cfg, db, None, engine)
    finally:
        main.OPTIONS["export_kind"] = ""
    data = (tmp_path / "friday_trades.csv").read_text()
    assert "id,ts,market,symbol,qty,entry,exit,pnl,reason" in data
    assert "RELIANCE" in data


def test_export_positions(cfg, db, engine, tmp_path, monkeypatch):
    """The export command writes a CSV of open positions."""
    import main
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    db.record_prices("IN", {"RELIANCE": 2950.0})
    monkeypatch.chdir(tmp_path)
    main.OPTIONS["export_kind"] = "positions"
    try:
        main.cmd_export(cfg, db, None, engine)
    finally:
        main.OPTIONS["export_kind"] = ""
    data = (tmp_path / "friday_positions.csv").read_text()
    assert "market,symbol,qty,avg_price,last,unrealised,stop" in data
    assert "RELIANCE" in data


def test_daily_loss_halt_unrealized(cfg, db, engine):
    """A big unrealised loss triggers the per-market daily-loss halt."""
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    db.record_prices("IN", {"RELIANCE": 2000.0})  # -4500 unrealised, limit is 3000
    d = engine.submit(intent(sym="TCS", qty=5, price=4000.0, stop=3900.0))
    assert d.approved is False
    assert "daily loss limit" in d.reason
    assert engine.halted is True
    engine.resume()
    assert engine.halted is False


def test_doctor_with_engine(cfg, db, engine, monkeypatch):
    """Doctor reports core-alive and the safety switches when given an engine."""
    from friday import doctor
    from friday.doctor import run_checks
    # Stub the network probe: the suite stays offline, the row still appears.
    monkeypatch.setattr(doctor, "_probe_yahoo",
                        lambda timeout_s=4.0: (True, "HTTP 200 (stub)"))
    names = [c[0] for c in run_checks(cfg, db, engine)]
    assert "core alive" in names
    assert "kill switch" in names
    assert "risk halt" in names
    assert "yahoo reachability" in names
    assert any(n.startswith("price freshness") for n in names)


def test_dashboard_command(cfg, db, engine, tmp_path, monkeypatch, capsys):
    """The dashboard command writes a standalone dashboard.html."""
    import main
    monkeypatch.chdir(tmp_path)
    main.cmd_dashboard(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "dashboard.html" in out
    html = (tmp_path / "dashboard.html").read_text()
    assert "FRIDAY" in html
    assert "<title>FRIDAY dashboard</title>" in html


def test_is_alive_heartbeat(db):
    """A fresh heartbeat stamp makes is_alive() True (the watcher-mode fix relies on this)."""
    from friday.heartbeat import is_alive, ping
    assert is_alive(db) is False          # no heartbeat yet
    ping(db)                              # stamp the heartbeat
    assert is_alive(db) is True           # fresh -> alive


def test_app_live_flag_uses_heartbeat(cfg, db, engine):
    """The app window's 'live' flag is True when the heartbeat says FRIDAY is alive,
    even if this window did not start the core (watcher mode)."""
    from friday.api import LocalSource
    from friday.heartbeat import is_alive, ping
    ping(db)                               # simulate a running core's heartbeat
    # watcher mode: no core started in this window, but heartbeat fresh -> live True
    core = None
    live = core is not None or is_alive(db)
    assert live is True
    src = LocalSource(cfg, db, engine, live=live)
    assert src.snapshot()["alive"] is True



def test_local_source_commands(cfg, db, engine):
    """Dashboard/API commands advertised in why() actually work, incl. unkill."""
    from friday.api import LocalSource
    src = LocalSource(cfg, db, engine)
    engine.set_kill(True)
    assert src.command("unkill") == "Kill switch off."
    assert engine.kill_switch is False
    engine.set_kill(True)
    assert src.command("kill switch off").startswith("Kill switch off")
    assert engine.kill_switch is False
    assert src.command("kill switch").startswith("Kill switch ON")
    assert engine.kill_switch is True
    assert src.command("progress").startswith("Progress:")
    assert "briefing" in src.command("brief me").lower()
    assert src.command("analysis agent") == "No agent run records yet."


def test_scheduler_counts_runs_and_errors_cumulatively(db):
    """Recorded agent meta accumulates runs/errors instead of resetting to 1."""
    from friday.core import _recorder
    from friday.scheduler import Job, Scheduler
    sch = Scheduler()
    ok_job = Job("ok-job", lambda: "fine", 60, record=_recorder(db, "ok-job"))
    sch._run_job(ok_job)
    sch._run_job(ok_job)
    meta = db.get_state_json("agent:ok-job")
    assert meta["runs"] == 2
    assert meta["errors"] == 0
    assert meta["running"] is False
    assert ok_job.runs == 2

    def boom():
        raise RuntimeError("bang")

    bad_job = Job("bad-job", boom, 60, record=_recorder(db, "bad-job"))
    sch._run_job(bad_job)
    meta = db.get_state_json("agent:bad-job")
    assert meta["runs"] == 1
    assert meta["errors"] == 1
    assert "RuntimeError" in meta["last_error"]
    assert bad_job.errors == 1


def test_scoreboard_pct_is_return_on_deployable_capital(cfg, db, engine):
    """FRIDAY % = day P&L / (max position x max open), not a pinned +/-1%."""
    from friday.core import _scoreboard_job
    from friday.db import today_utc
    engine.submit(intent(qty=5, price=2900.0, stop=2800.0))
    db.record_prices("IN", {"RELIANCE": 2900.0})
    db.record_prices("IN", {"RELIANCE": 3000.0})  # +100/share -> +500 unrealised
    _scoreboard_job(cfg, db, None, engine, Market.IN).fn()
    rows = db.scoreboard_rows()
    assert rows
    day, _market, friday_pct, hold_pct = rows[0]
    assert str(day) == str(today_utc())
    # deployable capital for IN is 50000 x 5 = 250000 -> +500 is +0.20%
    assert friday_pct == pytest.approx(0.2)
    assert hold_pct == pytest.approx((3000 / 2900 - 1) * 100)


def test_voice_recognizer_hook_is_used():
    """An injected STT recognizer turns samples into a command string."""
    import queue

    from friday.voice import VoiceManager
    vm = VoiceManager(queue.Queue(), {}, recognizer=lambda samples, sr: "Status")
    assert vm._recognize(object()) == "status"
    assert VoiceManager(queue.Queue(), {}).recognizer is None


def test_demo_command_runs(cfg, db, engine, capsys):
    """`python main.py demo` runs end-to-end (regression: helper/loop name clash)."""
    import main
    main.cmd_demo(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "APPROVED" in out
    assert "halted now False" in out


def test_engine_rejects_invalid_orders(engine):
    """Qty/price/stop sanity: degenerate orders are rejected, never traded."""
    d = engine.submit(intent(qty=0))
    assert not d.approved and "qty must be positive" in d.reason
    d = engine.submit(intent(qty=-3))
    assert not d.approved and "qty must be positive" in d.reason
    d = engine.submit(intent(price=100.0, stop=100.0))
    assert not d.approved and "below the buy price" in d.reason
    d = engine.submit(intent(price=100.0, stop=110.0))
    assert not d.approved and "below the buy price" in d.reason
    assert engine.submit(intent(qty=5, price=100.0, stop=95.0)).approved
    d = engine.submit(intent(side=Side.SELL, qty=0, price=100.0, stop=None))
    assert not d.approved and "qty must be positive" in d.reason
    d = engine.submit(intent(side=Side.SELL, qty=1, price=0, stop=None))
    assert not d.approved and "price must be positive" in d.reason


def test_kill_switch_and_halt_allow_sells(engine):
    """Kill switch/halt block new buys; selling to reduce risk stays allowed."""
    assert engine.submit(intent(qty=5, price=100.0, stop=95.0)).approved
    assert engine.submit(intent(sym="TCS", qty=5, price=100.0, stop=95.0)).approved
    engine.set_kill(True)
    d = engine.submit(intent(side=Side.SELL, qty=5, price=110.0, stop=None))
    assert d.approved
    engine.set_kill(False)
    engine.halted = True
    d = engine.submit(intent(sym="TCS", side=Side.SELL, qty=5, price=110.0, stop=None))
    assert d.approved


def test_broker_failure_becomes_rejection(cfg, db):
    """A broker API failure on buy is a recorded rejection, not an exception."""
    class BoomBroker(PaperBroker):
        def buy(self, symbol, qty, price):
            raise RuntimeError("api down")

    eng = Engine(cfg, db, {Market.IN: BoomBroker("boom", db, market=Market.IN)}, StubNotifier(db))
    d = eng.submit(intent())
    assert not d.approved
    assert "broker buy failed" in d.reason


def test_partial_sell_keeps_stop_loss(engine):
    """Selling part of a position must not drop the stop on the remainder."""
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    broker = engine.brokers[Market.IN]
    assert broker.stops["RELIANCE"] == 95.0
    engine.submit(intent(side=Side.SELL, qty=2, price=110.0, stop=None))
    assert broker.stops["RELIANCE"] == 95.0
    engine.submit(intent(side=Side.SELL, qty=3, price=110.0, stop=None))
    assert "RELIANCE" not in broker.stops


def test_is_holiday_observed_new_year():
    """Jan 1 2028 is a Saturday -> observed Fri Dec 31 2027 (next year's set)."""
    from datetime import date

    from friday.holidays import is_holiday
    assert is_holiday(Market.US, date(2027, 12, 31)) is True
    assert is_holiday(Market.UK, date(2027, 12, 31)) is True
    assert is_holiday(Market.US, date(2027, 12, 30)) is False


def test_performance_vs_hold_first_last_and_realized(cfg, db, engine):
    """Benchmark uses first/last stored prices (not MAX); FRIDAY P&L = realised+unrealised."""
    from datetime import timedelta

    from friday.analytics import performance_vs_hold
    from friday.db import today_utc
    today = today_utc()
    d10 = (today - timedelta(days=10)).isoformat()
    for ts, px in [(f"{d10}T10:00:00+00:00", 100.0), (f"{d10}T11:00:00+00:00", 120.0),
                   (f"{today.isoformat()}T10:00:00+00:00", 200.0),
                   (f"{today.isoformat()}T11:00:00+00:00", 180.0)]:
        db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
                 (ts, "IN", "TCS", px))
    engine.submit(intent(sym="TCS", qty=5, price=100.0, stop=95.0))  # unrealised 5*(180-100)=+400
    db.record_trade("IN", "TCS", 1, 100.0, 350.0, 250.0, "manual")   # realised today +250
    perf = {p["market"]: p for p in performance_vs_hold(cfg, db, engine, days=30)}
    assert perf["IN"]["benchmark_pct"] == pytest.approx(80.0)
    assert perf["IN"]["friday_pnl"] == pytest.approx(650.0)


def test_db_preserves_fractional_qty(db):
    """Fractional crypto quantities are stored as-is, not truncated to int."""
    db.record_order("CRYPTO", "BTC-USD", "buy", 0.5, 60000.0, 55000.0, "filled", "t")
    db.record_order("IN", "RELIANCE", "buy", 5, 100.0, 95.0, "filled", "t")
    db.record_trade("CRYPTO", "BTC-USD", 0.5, 60000.0, 61000.0, 500.0, "x")
    qtys = [float(r["qty"]) for r in db._query("SELECT qty FROM orders ORDER BY id")]
    assert qtys == [0.5, 5.0]
    assert float(db.all_trades()[0][4]) == 0.5


def test_notifier_broken_channel_never_crashes(db):
    """A failing delivery channel is logged, never raised; info stays quiet
    unless marked important; later channels still receive the alert."""
    from friday.notify import Notifier

    class Boom:
        def __call__(self, level, msg):
            raise OSError("channel down")

    seen = []

    def ok(level, msg):
        seen.append((level, msg))

    n = Notifier(db, [Boom(), ok])
    n.send("critical", "test")           # must not raise despite Boom
    assert seen == [("critical", "test")]
    n.send("info", "routine")            # info suppressed unless important
    assert len(seen) == 1
    n.send("info", "fill", important=True)
    assert seen[-1] == ("info", "fill")
    rows = db._query("SELECT msg FROM events WHERE level='warn'")
    assert any("Boom" in r["msg"] and "channel down" in r["msg"] for r in rows)



def test_voice_phrase_emitted_after_wake():
    """After a clap, a full phrase window is recognised and emitted once."""
    import queue

    import numpy as np

    from friday.voice import VoiceManager
    events = queue.Queue()
    vm = VoiceManager(events, {}, recognizer=lambda samples, sr: "Status")
    loud = np.full((4096, 1), 0.5, dtype=np.float32)
    vm._on_audio(loud, 4096, None, None)  # clap -> wake
    for _ in range(7):                    # >1.6s of phrase audio
        vm._on_audio(loud, 4096, None, None)
    kinds = []
    while not events.empty():
        kinds.append(events.get())
    assert ("wake", "clap") in kinds
    assert ("phrase", "status") in kinds
    assert vm._wake is False


def test_sentiment_observations_deduped_per_day():
    """Multiple readings same day/symbol count once (the latest one)."""
    from friday.sentiment_check import observations
    rows = [(1, "2026-01-05T10:00:00+00:00", "IN", "RELIANCE", 0.5, "bullish", "x", 3),
            (2, "2026-01-05T15:00:00+00:00", "IN", "RELIANCE", -0.5, "bearish", "y", 4)]
    prices = [("2026-01-05", "IN", "RELIANCE", 100.0), ("2026-01-06", "IN", "RELIANCE", 110.0)]
    obs = observations(rows, prices)
    assert len(obs) == 1
    assert obs[0]["label"] == "bearish"


def test_api_rejects_non_object_json(cfg, db, engine):
    """POST /command with a JSON array or garbage gets a clean 400, not a crash."""
    import http.client

    from friday.api import make_server, serve_in_thread
    srv = make_server(cfg, db, engine, "127.0.0.1", 0, "")
    serve_in_thread(srv)
    port = srv.server_address[1]
    try:
        for body in ("[1,2]", "{bad json"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/command", body=body,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 400, body
    finally:
        srv.shutdown()
        srv.server_close()


def test_env_float_fallback(monkeypatch):
    """Bogus numeric env values fall back to defaults instead of crashing."""
    import main
    monkeypatch.setenv("CLAP_SENSITIVITY", "high")
    assert main._env_float("CLAP_SENSITIVITY", 1.0) == 1.0
    monkeypatch.setenv("CLAP_SENSITIVITY", "2.5")
    assert main._env_float("CLAP_SENSITIVITY", 1.0) == 2.5
    monkeypatch.delenv("CLAP_SENSITIVITY", raising=False)
    assert main._env_float("CLAP_SENSITIVITY", 1.0) == 1.0


def test_voice_start_survives_bad_device(monkeypatch):
    """InputStream() raising (bad device) -> start() False, no exception."""
    import queue

    import friday.voice as voice_mod
    from friday.voice import VoiceManager

    class BoomSD:
        @staticmethod
        def InputStream(**kw):
            raise RuntimeError("no such device")

    monkeypatch.setattr(voice_mod, "_AUDIO_OK", True)
    monkeypatch.setattr(voice_mod, "sd", BoomSD)
    vm = VoiceManager(queue.Queue(), {})
    assert vm.start() is False
    assert vm._stream is None


def test_empty_log_message_does_not_crash_displays(cfg, db, engine, capsys):
    """An event with an empty message must not IndexError logs/status."""
    import main
    db.log("warn", "")
    main.cmd_logs(cfg, db, None, engine)
    main.cmd_status(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "event log" in out


def test_dashboard_token_prompt_once():
    """The live dashboard asks for the API token at most once per page load."""
    from friday.dashboard import render_page
    html = render_page(None, live=True)
    assert "tokenAsked" in html


def test_agents_rows_grouped_by_market():
    """Agents are arranged India -> US -> UK -> Crypto -> shared, with labels."""
    from friday.viewmodel import agent_market, agents_rows
    agents = {
        "weekly-digest": {"ok": True, "runs": 9},
        "CRYPTO-data": {"ok": True, "runs": 3},
        "US-signals": {"ok": True, "runs": 2},
        "in-data": {"ok": True, "runs": 5},  # legacy lowercase prefix still groups to IN
        "UK-research": {"ok": False, "runs": 1},
        "heartbeat": {"ok": True, "runs": 7},
        "IN-news": {"ok": True, "runs": 4},
    }
    rows = agents_rows(agents)
    assert [r["name"] for r in rows] == [
        "in-data", "IN-news", "US-signals", "UK-research", "CRYPTO-data",
        "heartbeat", "weekly-digest"]
    assert [r["market"] for r in rows] == ["IN", "IN", "US", "UK", "CRYPTO", "SHARED", "SHARED"]
    assert rows[0]["group"] == "India (IN)"
    assert rows[-1]["group"] == "Shared / core"
    assert agent_market("core-alive") == "SHARED"


def test_agents_command_grouped_by_market(cfg, db, engine, capsys):
    """`python main.py agents` prints market sections in IN, US, UK, CRYPTO order."""
    import main
    for name in ("CRYPTO-data", "US-data", "heartbeat", "IN-data", "UK-data"):
        db.set_state_json(f"agent:{name}", {"ok": True, "runs": 1, "errors": 0, "seconds": 0.1})
    main.cmd_agents(cfg, db, None, engine)
    out = capsys.readouterr().out
    heads = ["India (IN)", "US (US)", "UK (UK)", "Crypto (CRYPTO)", "Shared / core"]
    idx = [out.index(h) for h in heads]
    assert idx == sorted(idx)
    # each agent appears under its own market heading
    assert idx[0] < out.index("IN-data") < idx[1]
    assert idx[3] < out.index("CRYPTO-data") < idx[4]


def test_fit_window_size_clamps_to_screen():
    from friday.viewmodel import fit_window_size
    # Big screen: the wanted size is used unchanged.
    assert fit_window_size(1920, 1080) == (1100, 760)
    # Laptop screen: height clamped to screen minus margin.
    assert fit_window_size(1366, 768) == (1100, 744)
    # Small/scaled display: both dimensions clamp, so the pinned chat
    # command box at the bottom stays on screen and typeable.
    assert fit_window_size(800, 600) == (776, 576)
    assert fit_window_size(1024, 600) == (1000, 576)
    # Degenerate tiny screen: floors keep a usable minimum.
    assert fit_window_size(320, 240) == (296, 216)
    # Custom wanted size still clamps.
    assert fit_window_size(1920, 1080, want_w=2000, want_h=1200) == (1896, 1056)


def test_app_chat_is_reserved_space_before_tabs():
    """The chat log + command entry must be packed before the expanding
    tabs notebook, or tk.pack lets the notebook starve the log of height
    and FRIDAY's replies become invisible ("chat not responding"). The
    GUI cannot run headless here, so guard the build/pack order in source.
    """
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent.joinpath('friday', 'app.py').read_text()
    init_seg = src.split('def _build_header', 1)[0]
    assert init_seg.index('self._build_chat()') < init_seg.index('self._build_tabs()')
    chat_seg = src.split('def _build_chat', 1)[1].split('def _append_log', 1)[0]
    # Command entry pinned to the bottom, log directly above it.
    assert chat_seg.index('cmd_frame.pack(side=tk.BOTTOM') < chat_seg.index('chat_frame.pack(side=tk.BOTTOM')
    assert 'self.entry.focus_set()' in chat_seg
    assert 'self._on_command' in chat_seg


def test_yf_news_parses_nested_get_news_shape(monkeypatch):
    """yfinance >= 0.2.50 get_news returns {"id", "content": {...}} items.
    Reading only flat keys used to yield zero headlines, starving the
    research -> sentiment -> signals pipeline (no position ever opened)."""
    from datetime import datetime

    import friday.agents.news as news_mod
    now_iso = datetime.now(UTC).isoformat()

    class FakeTicker:
        def __init__(self, sym):
            pass

        def get_news(self, count=10):
            return [
                {"id": "1", "content": {"title": "Profits surge past estimates",
                                        "provider": {"displayName": "Reuters"},
                                        "pubDate": now_iso}},
                {"id": "2", "content": {"title": "Brokerage sees record growth",
                                        "provider": "Moneycontrol",
                                        "pubDate": now_iso}},
            ]

    monkeypatch.setattr(news_mod.yf, "Ticker", FakeTicker)
    out = news_mod.yf_news("RELIANCE.NS", count=5, region="IN")
    assert [h["title"] for h in out] == ["Profits surge past estimates",
                                        "Brokerage sees record growth"]
    assert out[0]["publisher"] == "Reuters"
    assert out[1]["publisher"] == "Moneycontrol"
    assert out[0]["age_min"] is not None and out[0]["age_min"] < 5


def test_yf_news_parses_legacy_flat_shape(monkeypatch):
    import time

    import friday.agents.news as news_mod

    class FakeTicker:
        def __init__(self, sym):
            pass

        def get_news(self, count=10):
            return [{"title": "Legacy flat headline", "publisher": "Yahoo Finance",
                     "providerPublishTime": int(time.time()) - 3600}]

    monkeypatch.setattr(news_mod.yf, "Ticker", FakeTicker)
    out = news_mod.yf_news("TCS.NS", count=5, region="IN")
    assert out[0]["title"] == "Legacy flat headline"
    assert 55 < out[0]["age_min"] < 65


def test_yf_news_rss_fallback_when_get_news_empty(monkeypatch):
    import friday.agents.news as news_mod

    class FakeTicker:
        def __init__(self, sym):
            pass

        def get_news(self, count=10):
            return []

    monkeypatch.setattr(news_mod.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(news_mod, "_rss_fallback",
                        lambda symbol, count, region="US": [
                            {"title": "rss item", "publisher": "rss", "age_min": None}])
    out = news_mod.yf_news("INFY.NS", count=5, region="IN")
    assert out == [{"title": "rss item", "publisher": "rss", "age_min": None}]


def test_research_records_sentiment_from_stored_news(cfg, db, monkeypatch):
    """With no fresh direct fetch, research scores the headlines the news
    agent stored (every 30 min) instead of recording nothing."""
    import friday.agents.research_agent as ra
    fetched = []
    monkeypatch.setattr(ra, "yf_news",
                        lambda *a, **k: fetched.append(a[0] if a else None) or [])
    monkeypatch.setattr(ra, "get_fundamentals", lambda db, ticker: {})
    db.set_state_json("news:IN:RELIANCE", [
        {"title": "Record profit surge as company beats earnings estimates strongly",
         "publisher": "Reuters"},
        {"title": "Shares rally after brokerages upgrade target on excellent growth outlook",
         "publisher": "Moneycontrol"},
        {"title": "Investors cheer exceptional results and robust demand outlook",
         "publisher": "ET"},
    ])
    agent = ra.ResearchAgent(cfg, db, StubNotifier(db))
    res = agent.run(Market.IN)
    assert res["RELIANCE"]["n_headlines"] == 3
    rows = db._query("SELECT score FROM sentiment WHERE market='IN' AND symbol='RELIANCE'")
    assert rows and float(rows[0]["score"]) > 0.3
    # Stored headlines were sufficient, so research must not have spent a
    # second Yahoo fetch on RELIANCE (the news agent already fetched them).
    assert "RELIANCE.NS" not in fetched


def test_signal_agent_buys_on_fresh_bullish_sentiment_and_uptrend(cfg, db, engine, monkeypatch):
    import friday.agents.signal_agent as sa
    db.record_prices("IN", {"RELIANCE": 174.5})
    db.record_sentiment("IN", "RELIANCE", 0.6, "bullish", "test", 4)
    bars = pd.DataFrame({"Close": [100.0 + i * 0.5 for i in range(150)]})  # last 174.5, rising
    monkeypatch.setattr(sa, "yf_bars", lambda ticker, period="1y": bars)
    agent = sa.SignalAgent(cfg, db, engine)
    d = agent._decide(Market.IN, "RELIANCE")
    assert d["action"] == "buy" and d["executed"], d
    broker = engine.brokers[Market.IN]
    pos = broker.get_positions().get("RELIANCE")
    assert pos is not None and pos.qty > 0
    assert 0 < broker.stops.get("RELIANCE", 0) < pos.avg_price


def test_agents_scan_fast_intervals(cfg, db, engine):
    """Agents must scan intraday, not daily: data/stop/price jobs every
    30-60s, news/research/trend/pulse/audit every 5 min, signals every
    10 min (was 300s-86400s, so a fresh install effectively never lined
    up fresh prices + sentiment + signal on the same day)."""
    from friday.core import (
        _data_job,
        _news_job,
        _news_pulse_job,
        _price_check_job,
        _research_job,
        _signals_job,
        _stop_monitor_job,
        _trend_scan_job,
    )
    n = StubNotifier(db)
    assert _data_job(cfg, db, n, engine, Market.IN).interval_s == 60.0
    assert _stop_monitor_job(cfg, db, n, engine, Market.IN).interval_s == 30.0
    assert _price_check_job(cfg, db, n, Market.IN).interval_s == 60.0
    assert _news_job(cfg, db, n, Market.IN).interval_s == 300.0
    assert _research_job(cfg, db, n, Market.IN).interval_s == 300.0
    assert _trend_scan_job(cfg, db, n, engine, Market.IN).interval_s == 300.0
    assert _news_pulse_job(cfg, db, n, Market.IN).interval_s == 300.0
    assert _signals_job(cfg, db, n, engine, Market.IN).interval_s == 600.0


def test_yf_news_sets_locale_region_per_market(monkeypatch):
    """get_news must run under the symbol's Yahoo locale: the default
    en-US/US locale returns no news for .L/.NS tickers, which starved
    UK/IN research (0 headlines stored)."""
    from types import SimpleNamespace

    import friday.agents.news as news_mod
    captured = {}

    class FakeTicker:
        def __init__(self, sym):
            pass

        def get_news(self, count=10):
            captured["region"] = fake_config.locale.region
            captured["lang"] = fake_config.locale.lang
            return [{"id": "1", "content": {"title": "UK stocks rally",
                                            "provider": {"displayName": "Reuters"},
                                            "pubDate": "2026-12-30T12:00:00Z"}}]

    fake_config = SimpleNamespace(locale=SimpleNamespace(region="US", lang="en-US"))
    monkeypatch.setattr(news_mod.yf, "config", fake_config)
    monkeypatch.setattr(news_mod.yf, "Ticker", FakeTicker)
    out = news_mod.yf_news("VOD.L", count=5, region="GB")
    assert captured == {"region": "GB", "lang": "en-GB"}
    assert out[0]["title"] == "UK stocks rally"


def test_fmt_ts_uses_local_time():
    """Agent/alert timestamps must render in local time, not raw UTC
    (an IST user otherwise sees 13:49 for 19:19 and bogus 'closed')."""
    from datetime import datetime

    from friday.viewmodel import fmt_ts
    dt = datetime(2026, 12, 30, 13, 49, tzinfo=UTC)
    expected = dt.astimezone().strftime("%d %b %H:%M")
    assert fmt_ts(dt.isoformat()) == expected
    assert fmt_ts("2026-12-30T13:49:00Z") == expected
    assert fmt_ts("") == "-"
    assert fmt_ts("garbage") == "garbage"


def test_signal_agent_skips_symbol_priced_above_position_limit(cfg, db, engine, monkeypatch):
    """A stock whose single unit exceeds the position limit (e.g. ₹59,923
    vs the ₹50,000 cap) must be skipped gracefully, not forced into a
    qty=1 order the engine rejects on every scan."""
    import friday.agents.signal_agent as sa
    db.record_prices("IN", {"RELIANCE": 59923.0})
    db.record_sentiment("IN", "RELIANCE", 0.6, "bullish", "test", 4)
    bars = pd.DataFrame({"Close": [41000.0 + i * 127 for i in range(150)]})  # last 59923, rising
    monkeypatch.setattr(sa, "yf_bars", lambda ticker, period="1y": bars)
    d = sa.SignalAgent(cfg, db, engine)._decide(Market.IN, "RELIANCE")
    assert d["action"] == "hold" and not d["executed"]
    assert "position limit" in d["reason"]
    assert engine.brokers[Market.IN].get_positions() == {}


def test_signal_agent_buys_fractional_crypto_within_limit(cfg, db, engine, monkeypatch):
    """BTC at $94,900 vs the $100 position cap: whole qty is 0, so size a
    fractional coin (floored to the limit) instead of forcing qty=1 into
    a guaranteed rejection. Other coins (ETH/BNB/SOL) had the same bug."""
    import friday.agents.signal_agent as sa
    db.record_prices("CRYPTO", {"BTC": 94900.0})
    db.record_sentiment("CRYPTO", "BTC", 0.6, "bullish", "test", 4)
    bars = pd.DataFrame({"Close": [80000.0 + i * 100 for i in range(150)]})  # last 94900, rising
    monkeypatch.setattr(sa, "yf_bars", lambda ticker, period="1y": bars)
    d = sa.SignalAgent(cfg, db, engine)._decide(Market.CRYPTO, "BTC")
    assert d["action"] == "buy" and d["executed"], d
    broker = engine.brokers[Market.CRYPTO]
    pos = broker.get_positions().get("BTC")
    assert pos is not None and 0 < pos.qty < 1
    assert pos.qty * pos.avg_price <= 100.0
    assert 0 < broker.stops.get("BTC", 0) < pos.avg_price


def test_news_pulse_uses_stored_headlines_and_dedupes(cfg, db):
    """News pulse reads stored headlines (no own Yahoo fetch) and alerts
    only when the top set changes — at the 5-min cadence, re-sending the
    same pulse every run spammed an alert per market every 5 minutes."""
    from friday.core import _news_pulse_job
    n = StubNotifier(db)
    for sym in ("RELIANCE", "TCS", "INFY"):
        db.set_state_json(f"news:IN:{sym}",
                          [{"title": f"{sym} headline one", "publisher": "Reuters"}])
    job = _news_pulse_job(cfg, db, n, Market.IN)
    assert "3 headlines" in job.fn()
    assert len(n.messages) == 1
    assert job.fn().endswith("(unchanged)")
    assert len(n.messages) == 1
    db.set_state_json("news:IN:RELIANCE",
                      [{"title": "RELIANCE BREAKING headline", "publisher": "Reuters"}])
    assert "3 headlines" in job.fn()
    assert len(n.messages) == 2


def test_data_agent_batch_download_and_fallback(cfg, db, monkeypatch):
    """One batched yf.download per market run (not 32 history calls);
    tickers missing from the batch fall back to the per-symbol fetch."""
    import friday.agents.data_agent as da
    idx = pd.date_range("2026-12-28", periods=3, freq="D")
    cols = pd.MultiIndex.from_product([["RELIANCE.NS", "TCS.NS"],
                                       ["Open", "Close", "Volume"]])
    frame = pd.DataFrame(
        [[2490.0, 2500.5, 100, 3890.0, 3900.25, 100]] * 3, index=idx, columns=cols)

    def fake_download(tickers, **kw):
        assert kw.get("group_by") == "ticker"
        return frame

    monkeypatch.setattr(da.yf, "download", fake_download)
    agent = da.DataAgent(db, {}, StubNotifier(db),
                         watchlist={Market.IN: ["RELIANCE", "TCS"]})
    got = agent.run(Market.IN)
    assert got == {"RELIANCE": 2500.5, "TCS": 3900.25}
    assert db.last_prices("IN") == {"RELIANCE": 2500.5, "TCS": 3900.25}

    def boom(*a, **k):
        raise RuntimeError("yahoo down")

    monkeypatch.setattr(da.yf, "download", boom)
    monkeypatch.setattr(da.DataAgent, "_price_for", lambda self, m, s: 111.0)
    assert agent.run(Market.IN) == {"RELIANCE": 111.0, "TCS": 111.0}


def test_weekly_digest_sent_once_per_monday(cfg, db, engine, monkeypatch):
    from datetime import date

    from friday import core
    monkeypatch.setattr(core, "today_utc", lambda: date(2026, 12, 28))  # a Monday
    n = StubNotifier(db)
    job = core._digest_job(cfg, db, n, engine)
    assert job.fn() == "digest sent"
    assert job.fn() == "already sent today"
    assert len(n.messages) == 1


def test_buy_limit_is_per_position_not_cumulative(engine):
    """MAX_POSITION_VALUE caps EACH position (deployable capital =
    cap x max_open): a second symbol within its own cap must be allowed
    even when combined held value exceeds the single-position cap.
    Regression: the old cumulative check rejected every second
    full-size buy in a market, capping each market at 1 position."""
    d1 = engine.submit(intent(sym="RELIANCE", qty=10, price=2900.0, stop=2800.0))  # 29,000
    assert d1.approved, d1.reason
    d2 = engine.submit(intent(sym="TCS", qty=10, price=2900.0, stop=2800.0))  # +29,000 -> 58,000 total
    assert d2.approved, d2.reason
    # Adding to one symbol beyond its OWN cap is still rejected.
    d3 = engine.submit(intent(sym="RELIANCE", qty=10, price=2900.0, stop=2800.0))
    assert not d3.approved and "position size above limit" in d3.reason


def test_fundamentals_normalize_analyst_and_quality(cfg):
    from friday.agents.fundamentals import (
        analyst_score,
        normalize_info,
        quality_reasons,
    )
    info = normalize_info({"trailingPE": 55.0, "returnOnEquity": -0.02,
                           "debtToEquity": 320.0, "dividendYield": 0.01,
                           "recommendationMean": 1.5, "numberOfAnalystOpinions": 12,
                           "targetMeanPrice": 3200.0})
    assert info["pe"] == 55.0 and info["roe"] == -0.02
    assert info["debt_to_equity"] == 3.2  # Yahoo reports percent
    assert analyst_score(info) == 0.75
    fails = quality_reasons(info, cfg)
    assert any("PE 55.0 > 40" in f for f in fails)
    assert any("ROE" in f for f in fails)
    assert any("D/E 3.20 > 2" in f for f in fails)
    # No data -> no failures, no analyst score (never blocks by itself).
    empty = normalize_info({})
    assert analyst_score(empty) is None
    assert quality_reasons(empty, cfg) == []
    # Too few analysts -> consensus ignored.
    thin = dict(info, recommendation=1.0, n_analysts=2)
    assert analyst_score(thin) is None
    assert analyst_score(dict(info, recommendation=5.0)) == -1.0


def test_research_blends_analyst_score(cfg, db, monkeypatch):
    """Recorded sentiment = (1-w)*headlines + w*analysts (w=ANALYST_WEIGHT),
    with the analyst + fundamentals detail in the stored reason."""
    import friday.agents.research_agent as ra
    heads = [
        {"title": "Record profit surge as company beats earnings estimates strongly",
         "publisher": "Reuters"},
        {"title": "Shares rally after brokerages upgrade target on excellent growth outlook",
         "publisher": "Moneycontrol"},
        {"title": "Investors cheer exceptional results and robust demand outlook",
         "publisher": "ET"},
    ]
    db.set_state_json("news:IN:RELIANCE", heads)
    info = {"pe": 22.0, "roe": 0.18, "debt_to_equity": 0.8, "dividend_yield": 0.01,
            "recommendation": 1.0, "n_analysts": 12, "target_mean": 3200.0}
    monkeypatch.setattr(ra, "get_fundamentals", lambda db_, ticker: info)
    monkeypatch.setattr(ra, "yf_news", lambda *a, **k: [])
    agent = ra.ResearchAgent(cfg, db, StubNotifier(db))
    res = agent.run(Market.IN)
    hs, _ = ra._offline_score(heads)
    expected = (1 - cfg.analyst_weight) * hs + cfg.analyst_weight * 1.0
    rows = db._query("SELECT score, reason FROM sentiment WHERE market='IN' AND symbol='RELIANCE'")
    assert rows and float(rows[0]["score"]) == pytest.approx(expected)
    assert "analyst +1.00 (n=12)" in rows[0]["reason"]
    assert "PE 22.0" in rows[0]["reason"]
    assert res["RELIANCE"]["analyst_score"] == 1.0


def test_signal_agent_fundamental_gate_blocks_overvalued(cfg, db, engine, monkeypatch):
    """With gate on, a PE above FUND_MAX_PE holds the buy even when
    sentiment + uptrend pass; with no cached fundamentals it passes."""
    import friday.agents.signal_agent as sa
    db.record_prices("IN", {"RELIANCE": 174.5})
    db.record_sentiment("IN", "RELIANCE", 0.6, "bullish", "test", 4)
    bars = pd.DataFrame({"Close": [100.0 + i * 0.5 for i in range(150)]})
    monkeypatch.setattr(sa, "yf_bars", lambda ticker, period="1y": bars)
    db.set_state_json("fundamentals:RELIANCE.NS", {
        "info": {"pe": 55.0, "roe": 0.20, "debt_to_equity": 0.5,
                 "dividend_yield": 0.0, "recommendation": 1.5,
                 "n_analysts": 10, "target_mean": 200.0},
        "ts": "2026-12-30T00:00:00+00:00"})
    d = sa.SignalAgent(cfg, db, engine)._decide(Market.IN, "RELIANCE")
    assert d["action"] == "hold" and not d["executed"]
    assert "fundamental quality filter" in d["reason"] and "PE 55.0 > 40" in d["reason"]
    assert engine.brokers[Market.IN].get_positions() == {}


def test_config_fundamentals_defaults():
    c = Config(paper_trading=True)
    assert c.analyst_weight == 0.3 and c.analyst_min_opinions == 3
    assert c.fundamentals_gate is True
    assert c.fund_max_pe == 40.0 and c.fund_min_roe == 0.05 and c.fund_max_debt_equity == 2.0


# -------------------------------------------------------------------------- scheduler overlap guard

def _wait_until(predicate, timeout_s=3.0):
    import time
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_scheduler_skips_when_previous_run_still_running(capsys):
    """A job whose previous run outlived its period is skipped, counted and
    logged -- never run concurrently with itself."""
    import threading
    import time

    from friday.scheduler import Job, Scheduler

    sch = Scheduler()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow():
        calls.append(1)
        started.set()
        release.wait(timeout=10)
        return "slow done"

    job = Job("slow-job", slow, 0.05)
    sch.add(job)
    try:
        sch.tick()  # first run starts (last_run=0 -> due immediately)
        assert started.wait(timeout=3)
        # Pretend the 50ms period elapsed twice while run #1 is still going.
        for expected_skips in (1, 2):
            job.last_run = time.time() - 10 * job.period
            sch.tick()
            assert job.skipped == expected_skips
            assert len(calls) == 1  # no overlapping second run started
            err = capsys.readouterr().err
            assert "slow-job" in err and "skipped" in err
    finally:
        release.set()
    assert _wait_until(lambda: job.runs == 1 and not job.running)
    # Once finished, the next due tick runs normally again (no catch-up burst).
    job.last_run = time.time() - 10 * job.period
    sch.tick()
    assert _wait_until(lambda: len(calls) == 2 and job.runs == 2)
    assert job.skipped == 2


def test_scheduler_fast_job_never_skips():
    """A job that finishes inside its period is never skipped."""
    import time

    from friday.scheduler import Job, Scheduler

    sch = Scheduler()
    calls = []
    job = Job("fast-job", lambda: calls.append(1) or "ok", 0.05)
    sch.add(job)
    for _ in range(3):
        job.last_run = time.time() - 10 * job.period
        sch.tick()
        assert _wait_until(lambda: not job.running)
    assert len(calls) == 3
    assert job.runs == 3
    assert job.skipped == 0


def test_scheduler_skip_counted_in_recorded_state(db):
    """Skips persist cumulatively via the recorder's skipped delta."""
    import threading
    import time

    from friday.core import _recorder
    from friday.scheduler import Job, Scheduler

    sch = Scheduler()
    started = threading.Event()
    release = threading.Event()

    def slow():
        started.set()
        release.wait(timeout=10)
        return "done"

    job = Job("slow-rec", slow, 0.05, record=_recorder(db, "slow-rec"))
    sch.add(job)
    try:
        sch.tick()
        assert started.wait(timeout=3)
        job.last_run = time.time() - 10 * job.period
        sch.tick()  # skipped while run #1 is in flight
        meta = db.get_state_json("agent:slow-rec")
        assert meta["skipped"] == 1
        assert meta["running"] is True
        assert meta["runs"] == 0  # the skipped tick is not a run
    finally:
        release.set()
    assert _wait_until(lambda: job.runs == 1 and not job.running)
    meta = db.get_state_json("agent:slow-rec")
    assert meta["runs"] == 1
    assert meta["skipped"] == 1  # the finishing run does not erase the skip
    assert meta["running"] is False


# -------------------------------------------------------------------------- doctor diagnostics

def test_doctor_yahoo_probe_times_out_instead_of_hanging(monkeypatch):
    """The probe is timeout-guarded: a hung attempt reports a timeout fast."""
    import time

    from friday import doctor

    def hang(timeout_s):
        time.sleep(1.5)
        return True, "HTTP 200"

    monkeypatch.setattr(doctor, "_yahoo_reachable_once", hang)
    t0 = time.monotonic()
    ok, detail = doctor._probe_yahoo(timeout_s=0.2)
    elapsed = time.monotonic() - t0
    assert ok is False
    assert "timed out" in detail
    assert elapsed < 1.0  # did not wait out the 1.5s hang


def test_doctor_yahoo_probe_exception_becomes_failure(monkeypatch):
    """An unexpected probe error is a failed check row, never a crash."""
    from friday import doctor

    def boom(timeout_s):
        raise RuntimeError("dns exploded")

    monkeypatch.setattr(doctor, "_yahoo_reachable_once", boom)
    ok, detail = doctor._probe_yahoo(timeout_s=1.0)
    assert ok is False
    assert "RuntimeError" in detail and "dns exploded" in detail


def test_doctor_yahoo_row_reports_reachability(monkeypatch, cfg, db):
    from friday import doctor
    from friday.doctor import run_checks

    monkeypatch.setattr(doctor, "_probe_yahoo",
                        lambda timeout_s=4.0: (True, "HTTP 200 (stub)"))
    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db)}
    assert rows["yahoo reachability"] == (True, "HTTP 200 (stub)")

    monkeypatch.setattr(doctor, "_probe_yahoo",
                        lambda timeout_s=4.0: (False, "timed out after 4s"))
    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db)}
    assert rows["yahoo reachability"][0] is False
    assert "timed out" in rows["yahoo reachability"][1]

    def exploding_probe(timeout_s=4.0):
        raise AssertionError("probe must not run when check_yahoo=False")

    monkeypatch.setattr(doctor, "_probe_yahoo", exploding_probe)
    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db, check_yahoo=False)}
    assert "yahoo reachability" not in rows


def test_doctor_price_freshness_open_market(monkeypatch, cfg, db):
    """Open market: fresh latest price passes; stale or missing prices fail."""
    from datetime import datetime, timedelta

    from friday import doctor
    from friday.doctor import run_checks

    monkeypatch.setattr(doctor, "is_open", lambda market, now=None: True)
    db.record_prices("IN", {"RELIANCE": 100.0})  # stamped now -> fresh
    old_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
             (old_ts, "US", "AAPL", 100.0))
    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db, check_yahoo=False)}
    assert rows["price freshness IN"][0] is True
    assert "latest price" in rows["price freshness IN"][1]
    assert rows["price freshness US"][0] is False
    assert "stale" in rows["price freshness US"][1]
    # Open (stubbed) but no prices stored at all -> fail with the reason.
    assert rows["price freshness CRYPTO"][0] is False
    assert "no prices" in rows["price freshness CRYPTO"][1]


def test_doctor_price_freshness_closed_market_never_fails(monkeypatch, cfg, db):
    """Closed market: stale or missing prices are expected, never a failure."""
    from datetime import datetime, timedelta

    from friday import doctor
    from friday.doctor import run_checks

    monkeypatch.setattr(doctor, "is_open", lambda market, now=None: False)
    old_ts = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
             (old_ts, "US", "AAPL", 100.0))
    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db, check_yahoo=False)}
    for m in ("IN", "US", "CRYPTO", "UK"):
        assert rows[f"price freshness {m}"][0] is True, m
    assert "market closed" in rows["price freshness US"][1]
    assert "latest price" in rows["price freshness US"][1]  # the stale ts is still reported
    assert "market closed" in rows["price freshness IN"][1]  # no prices yet, still OK when closed


def test_stop_monitor_docstring_matches_its_interval(cfg, db, engine):
    """Regression: the docstring said 'every 2 minutes' while the job ran
    every 30s -- the sweep cadence is a safety property, keep them in sync."""
    from friday.core import _stop_monitor_job

    job = _stop_monitor_job(cfg, db, StubNotifier(db), engine, Market.IN)
    assert job.interval_s == 30.0
    doc = (_stop_monitor_job.__doc__ or "").lower()
    assert "30" in doc
    assert "2 minutes" not in doc and "every 2" not in doc


# -------------------------------------------------------------------------- skipped display

def test_agents_command_shows_skipped(cfg, db, engine, capsys):
    """`python main.py agents` shows the overlap-guard skip count per agent
    (persisted by the scheduler; agents predating the guard read as 0)."""
    import main
    db.set_state_json("agent:in-data", {"ok": True, "runs": 42, "errors": 1,
                                        "skipped": 3, "seconds": 1.2, "detail": "12 prices"})
    db.set_state_json("agent:CRYPTO-data", {"ok": True, "runs": 7, "errors": 0,
                                            "seconds": 0.9, "detail": "5 prices"})
    main.cmd_agents(cfg, db, None, engine)
    out = capsys.readouterr().out
    header = next(line for line in out.splitlines() if line.startswith("agent"))
    assert "skipped" in header and header.index("errors") < header.index("skipped")
    rows = {line.split()[0]: line.split() for line in out.splitlines()
            if line.split()[:1] and line.split()[0] in ("in-data", "CRYPTO-data")}
    assert rows["in-data"][1:5] == ["ok", "42", "1", "3"]
    assert rows["CRYPTO-data"][1:5] == ["ok", "7", "0", "0"]  # no skipped key -> 0


def test_agents_rows_include_skipped():
    """View-model agent rows carry skipped (default 0) for app/dashboard."""
    from friday.viewmodel import agents_rows
    rows = agents_rows({
        "IN-data": {"ok": True, "runs": 5, "skipped": 2},
        "heartbeat": {"ok": True, "runs": 7},
    })
    by_name = {r["name"]: r for r in rows}
    assert by_name["IN-data"]["skipped"] == 2
    assert by_name["heartbeat"]["skipped"] == 0


def test_chat_agents_reply_includes_skipped(cfg, db, engine):
    """The chat 'agents' reply mentions skips only for agents that have any."""
    from friday.api import LocalSource
    db.set_state_json("agent:IN-data", {"ok": True, "runs": 5, "skipped": 2, "detail": "ok"})
    db.set_state_json("agent:heartbeat", {"ok": True, "runs": 9, "detail": "alive"})
    reply = LocalSource(cfg, db, engine).command("agents")
    assert "IN-data: ok (5 runs, 2 skipped," in reply
    hb_line = next(line for line in reply.splitlines() if "heartbeat" in line)
    assert "skipped" not in hb_line  # no skips -> no noise in the reply


def test_dashboard_agents_table_has_skipped_column():
    """Browser dashboard Agents table gains the Skipped column (6 cols)."""
    from friday.dashboard import render_page
    html = render_page(None, live=True)
    assert "<th>Skipped</th>" in html
    assert 'colspan="6"' in html and "emptyRow(6," in html


# ------------------------------------------------- completion: alerts, uptime, backup

def test_price_check_alerts_once_per_stale_episode(cfg, db, monkeypatch):
    """Open market + stale symbol -> one deduped warn; recovery re-arms it."""
    from datetime import UTC, datetime, timedelta

    from friday import core
    monkeypatch.setattr(core, "is_open", lambda market, now=None: True)
    n = StubNotifier(db)
    job = core._price_check_job(cfg, db, n, Market.IN)
    db.record_prices("IN", {"RELIANCE": 100.0})  # fresh (stamped now)
    old_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
             (old_ts, "IN", "TCS", 100.0))
    assert job.fn() == "1 fresh, 1 stale"
    warns = [m for lvl, m in n.messages if lvl == "warn"]
    assert len(warns) == 1 and "TCS" in warns[0] and "stale" in warns[0]
    assert job.fn() == "1 fresh, 1 stale"  # same episode: deduped, no second alert
    assert len([m for lvl, m in n.messages if lvl == "warn"]) == 1
    db.record_prices("IN", {"TCS": 101.0})  # recovery clears the episode
    assert job.fn() == "2 fresh, 0 stale"
    old2 = (datetime.now(UTC) - timedelta(hours=3)).isoformat(timespec="seconds")
    db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
             (old2, "IN", "INFY", 100.0))
    assert job.fn() == "2 fresh, 1 stale"
    warns = [m for lvl, m in n.messages if lvl == "warn"]
    assert len(warns) == 2 and "INFY" in warns[1]


def test_price_check_silent_when_market_closed(cfg, db, monkeypatch):
    """Closed market: stale prices are expected overnight -- counted, not alerted."""
    from datetime import UTC, datetime, timedelta

    from friday import core
    monkeypatch.setattr(core, "is_open", lambda market, now=None: False)
    n = StubNotifier(db)
    job = core._price_check_job(cfg, db, n, Market.IN)
    old_ts = (datetime.now(UTC) - timedelta(hours=5)).isoformat(timespec="seconds")
    db._exec("INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
             (old_ts, "IN", "TCS", 100.0))
    assert job.fn() == "0 fresh, 1 stale"
    assert [m for lvl, m in n.messages if lvl == "warn"] == []


def test_status_shows_uptime_and_last_downtime(cfg, db, engine, capsys):
    """status surfaces the recorded uptime + downtime history (previously write-only)."""
    from datetime import UTC, datetime, timedelta

    import main
    started = (datetime.now(UTC) - timedelta(hours=26)).isoformat(timespec="seconds")
    db.set_state("core_started", started)
    db.set_state_json("downtime_log", [
        {"from": "2026-12-30T00:00:00+00:00", "to": "2026-12-30T01:00:00+00:00", "seconds": 3600.0},
        {"from": "2026-12-31T00:00:00+00:00", "to": "2026-12-31T01:30:00+00:00", "seconds": 5400.0},
    ])
    main.cmd_status(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "uptime: 26 h" in out
    assert "last downtime: 1 h 30 min" in out
    assert "2 recorded stop(s)" in out


def test_backup_command_writes_restorable_copy(cfg, db, engine, tmp_path, capsys):
    """`main.py backup` writes a timestamped copy holding the same rows."""
    import sqlite3

    import main
    db.record_trade("IN", "RELIANCE", 1, 100.0, 110.0, 10.0, "x")
    dest = tmp_path / "backups"
    main.OPTIONS["backup_dest"] = str(dest)
    try:
        main.cmd_backup(cfg, db, None, engine)
    finally:
        main.OPTIONS["backup_dest"] = ""
    assert "backup written:" in capsys.readouterr().out
    files = list(dest.glob("friday-*.db"))
    assert len(files) == 1
    conn = sqlite3.connect(str(files[0]))
    try:
        n = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_scheduler_on_skip_callback_receives_name_and_count():
    """The scheduler fires on_skip(name, cumulative_skips) per overlap-skip."""
    import threading
    import time

    from friday.scheduler import Job, Scheduler

    sch = Scheduler()
    calls = []
    sch.on_skip = lambda name, skipped: calls.append((name, skipped))
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(timeout=10)
        return "done"

    job = Job("slow-job", slow, 0.05)
    sch.add(job)
    try:
        sch.tick()
        assert started.wait(timeout=3)
        for _ in range(2):
            job.last_run = time.time() - 10 * job.period
            sch.tick()
    finally:
        release.set()
    assert _wait_until(lambda: job.runs == 1 and not job.running)
    assert calls == [("slow-job", 1), ("slow-job", 2)]


def test_skip_alert_warns_every_fifth_skip(db):
    """Core wiring: warn at skipped counts 5, 10, ... only (bounded noise)."""
    from friday.core import _skip_alert

    n = StubNotifier(db)
    alert = _skip_alert(n)
    for count in (1, 4, 6, 9):
        alert("IN-data", count)
    assert n.messages == []
    alert("IN-data", 5)
    assert len(n.messages) == 1
    level, msg = n.messages[0]
    assert level == "warn" and "IN-data" in msg and "5 ticks skipped" in msg
    alert("IN-data", 10)
    assert len(n.messages) == 2


def test_version_flag_prints_package_version():
    """`python main.py --version` prints the package version and exits 0."""
    import subprocess
    import sys
    from pathlib import Path

    from friday import __version__
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run([sys.executable, "main.py", "--version"], cwd=root,
                          capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    assert __version__ in proc.stdout

# ------------------------------------------------- completion 2: restore, auto-backup, integrity

def test_db_backup_and_restore_roundtrip(tmp_path):
    """DB.backup_to writes a restorable copy and prunes old backups; restore brings rows back."""
    import os
    import time

    src = DB(str(tmp_path / "live.db"))
    src.record_trade("IN", "RELIANCE", 1, 100.0, 110.0, 10.0, "seed")
    dest = tmp_path / "backups"
    out, pruned = src.backup_to(str(dest))
    assert pruned == 0 and os.path.isfile(out)
    old = dest / "friday-20000101-000000.db"
    old.write_bytes(b"stale")
    old_ts = time.time() - 20 * 86400
    os.utime(old, (old_ts, old_ts))
    _out2, pruned2 = src.backup_to(str(dest))
    assert pruned2 == 1 and not old.exists()
    src._exec("DELETE FROM trades")
    assert src.all_trades() == []
    src.restore_from(out)
    assert len(src.all_trades()) == 1
    src.close()


def test_restore_from_rejects_bad_sources(tmp_path):
    """restore_from refuses missing files, non-FRIDAY databases, and restoring onto itself."""
    import sqlite3

    db = DB(str(tmp_path / "live.db"))
    with pytest.raises(ValueError):
        db.restore_from(str(tmp_path / "missing.db"))
    other = tmp_path / "other.db"
    conn = sqlite3.connect(str(other))
    conn.execute("CREATE TABLE unrelated(x)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        db.restore_from(str(other))
    with pytest.raises(ValueError):
        db.restore_from(db.path)
    db.close()


def test_doctor_checks_database_integrity(cfg, db):
    """Doctor reports the database integrity row (ok on a healthy database)."""
    from friday.doctor import run_checks

    rows = {name: (ok, detail) for name, ok, detail in run_checks(cfg, db, check_yahoo=False)}
    assert rows["database integrity"] == (True, "ok")


def test_daily_backup_job_guards_and_writes(tmp_path, cfg):
    """daily-backup writes once, skips within 20h, rewrites when stale; memory db is skipped."""
    from datetime import UTC, datetime, timedelta

    from friday.core import _backup_job

    mem = DB(":memory:")
    assert "in-memory" in _backup_job(cfg, mem).fn()
    file_db = DB(str(tmp_path / "live.db"))
    job = _backup_job(cfg, file_db)
    assert job.name == "daily-backup"
    assert job.fn().startswith("backup written:")
    assert len(list((tmp_path / "backups").glob("friday-*.db"))) == 1
    assert job.fn() == "daily backup recent, skipped"
    stale_last = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    file_db.set_state("last_backup", stale_last)
    assert job.fn().startswith("backup written:")
    file_db.close()


def test_restore_command_roundtrip(cfg, tmp_path):
    """`main.py restore <file>` replaces DB contents and takes a safety backup first."""
    import main

    src_db = DB(str(tmp_path / "src.db"))
    src_db.record_trade("IN", "RELIANCE", 1, 100.0, 110.0, 10.0, "seed")
    backup_file, _pruned = src_db.backup_to(str(tmp_path / "backups"))
    src_db.close()
    dst_db = DB(str(tmp_path / "dst.db"))
    main.OPTIONS["restore_src"] = backup_file
    try:
        main.cmd_restore(cfg, dst_db, None, None)
    finally:
        main.OPTIONS["restore_src"] = ""
    assert len(dst_db.all_trades()) == 1
    # source backup + the pre-restore safety backup of the (empty) destination
    assert len(list((tmp_path / "backups").glob("friday-*.db"))) >= 2
    dst_db.close()


def test_restore_command_usage_and_missing_file(cfg, db, capsys):
    """Restore without a file prints usage; a missing file exits nonzero without touching the DB."""
    import main

    main.OPTIONS["restore_src"] = ""
    main.cmd_restore(cfg, db, None, None)
    assert "Usage: python main.py restore" in capsys.readouterr().out
    main.OPTIONS["restore_src"] = "/nonexistent/friday-x.db"
    try:
        with pytest.raises(SystemExit) as exc:
            main.cmd_restore(cfg, db, None, None)
        assert exc.value.code == 1
    finally:
        main.OPTIONS["restore_src"] = ""

# ------------------------------------------------- completion 3: briefing throttle, day P&L, last beat

def test_assistant_briefing_throttle_window():
    """'brief me' inside the throttle window rebuffs without briefing or marking;
    outside it briefs and only marks on success (a failed briefing never marks)."""
    from datetime import UTC, datetime, timedelta

    from friday.assistant import Assistant

    calls = {"brief": 0, "mark": 0}

    def briefing():
        calls["brief"] += 1
        return "THE BRIEFING"

    def mark():
        calls["mark"] += 1

    future = (datetime.now(UTC) + timedelta(minutes=9)).isoformat(timespec="seconds")
    asst = Assistant(dict, lambda t: t, briefing, lambda: "", lambda: future, mark)
    reply = asst.ask("brief me")
    assert "recently" in reply and calls == {"brief": 0, "mark": 0}
    ok = Assistant(dict, lambda t: t, briefing, lambda: "", lambda: "", mark)
    assert ok.ask("briefing") == "THE BRIEFING"
    assert calls == {"brief": 1, "mark": 1}

    def boom():
        raise RuntimeError("nope")

    failing = Assistant(dict, lambda t: t, boom, lambda: "", lambda: "", mark)
    assert failing.ask("brief me") == "Briefing failed: nope"
    assert calls["mark"] == 1  # failure must not start the throttle


def test_appstate_mark_briefed_sets_throttle_expiry(tmp_path):
    """mark_briefed stores a ~10-minutes-ahead expiry and persists it."""
    from datetime import UTC, datetime, timedelta

    from friday.appstate import AppState

    path = str(tmp_path / "state.json")
    st = AppState(path)
    assert st.briefed_until == ""
    before = datetime.now(UTC)
    st.mark_briefed()
    until = datetime.fromisoformat(st.briefed_until)
    assert before + timedelta(minutes=9) < until < before + timedelta(minutes=11)
    assert AppState(path).briefed_until == st.briefed_until


def test_last_beat_tracks_ping(db):
    """heartbeat.last_beat is None before the first ping and the stamp afterwards."""
    from friday.heartbeat import is_alive, last_beat, ping

    assert last_beat(db) is None
    ping(db)
    assert last_beat(db) is not None
    assert is_alive(db)


def test_doctor_shows_last_beat(cfg, db, engine):
    """Doctor's core-alive row names the last heartbeat, fresh or stale."""
    from datetime import UTC, datetime, timedelta

    from friday.db import now_iso
    from friday.doctor import run_checks

    db.set_state("core_alive", now_iso())
    rows = {n: (ok, d) for n, ok, d in run_checks(cfg, db, engine, check_yahoo=False)}
    assert "heartbeat recent" in rows["core alive"][1]
    stale_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    db.set_state("core_alive", stale_ts)
    rows = {n: (ok, d) for n, ok, d in run_checks(cfg, db, engine, check_yahoo=False)}
    assert "not running" in rows["core alive"][1] and stale_ts in rows["core alive"][1]


def test_status_shows_recorded_today_pnl(cfg, db, engine, capsys):
    """`status` prints today's recorded per-market P&L when pnl-report has run."""
    import main
    from friday.db import today_utc

    main.cmd_status(cfg, db, None, engine)
    assert "today P&L" not in capsys.readouterr().out
    today = today_utc().isoformat()
    db.set_state_json(f"pnl:IN:{today}", {"realized": 10.0, "unrealized": 5.0, "total": 15.0})
    db.set_state_json(f"pnl:UK:{today}", {"realized": -3.5, "unrealized": 0.0, "total": -3.5})
    main.cmd_status(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "today P&L (recorded): IN +15.00" in out and "UK -3.50" in out


def test_snapshot_includes_recorded_today_pnl(cfg, db, engine):
    """LocalSource.snapshot carries pnl_today from the pnl:* state keys."""
    from friday.api import LocalSource
    from friday.db import today_utc

    src = LocalSource(cfg, db, engine, live=True)
    assert src.snapshot()["pnl_today"] == {}
    db.set_state_json(f"pnl:CRYPTO:{today_utc().isoformat()}",
                      {"realized": 1.0, "unrealized": 2.0, "total": 3.0})
    snap = src.snapshot()
    assert snap["pnl_today"]["CRYPTO"]["total"] == 3.0
    assert "IN" not in snap["pnl_today"]

# ------------------------------------------------- completion 4: report, config loading, digest, news, chat

_ENV_KEYS = [
    "PAPER_TRADING", "DB_PATH", "USDINR", "GBPINR", "GLOBAL_DAILY_LOSS_INR",
    "STOP_LOSS_MAX_PCT", "IN_MAX_POSITION_VALUE", "IN_MAX_OPEN_TRADES",
    "IN_MAX_DAILY_LOSS", "US_MAX_POSITION_VALUE", "US_MAX_OPEN_TRADES",
    "US_MAX_DAILY_LOSS", "CRYPTO_MAX_POSITION_VALUE", "CRYPTO_MAX_OPEN_TRADES",
    "CRYPTO_MAX_DAILY_LOSS", "UK_MAX_POSITION_VALUE", "UK_MAX_OPEN_TRADES",
    "UK_MAX_DAILY_LOSS", "RESEARCH_MAX_AGE_MIN", "SIGNAL_STOP_PCT",
    "SIGNAL_BUY_SENTIMENT", "SIGNAL_SMA_DAYS", "SIGNAL_MIN_HEADLINES",
    "ANALYST_WEIGHT", "ANALYST_MIN_OPINIONS", "FUNDAMENTALS_GATE",
    "FUND_MAX_PE", "FUND_MIN_ROE", "FUND_MAX_DEBT_EQUITY", "COST_IN_PCT",
    "COST_US_PCT", "COST_CRYPTO_PCT", "COST_UK_PCT", "DESKTOP_ALERT_LEVEL",
    "WATCH_EXTRA",
]


def test_load_config_defaults_and_coercions(tmp_path, monkeypatch):
    """load_config: clean env gives dataclass defaults; bad values fall back, good ones coerce."""
    from friday.config import load_config

    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    missing = str(tmp_path / "missing.env")
    cfg = load_config(missing)
    assert cfg.paper_trading is True and cfg.usdinr == 88.0 and cfg.signal_sma_days == 100
    assert cfg.watch_extra is False and cfg.fundamentals_gate is True
    assert cfg.in_max_open_trades == 5 and cfg.desktop_alert_level == "critical"
    monkeypatch.setenv("PAPER_TRADING", "")  # present-but-empty still means default
    assert load_config(missing).paper_trading is True
    monkeypatch.setenv("PAPER_TRADING", "false")
    monkeypatch.setenv("USDINR", "91.5")
    monkeypatch.setenv("IN_MAX_OPEN_TRADES", "7.9")
    monkeypatch.setenv("SIGNAL_SMA_DAYS", "not-a-number")
    monkeypatch.setenv("WATCH_EXTRA", "yes")
    monkeypatch.setenv("FUNDAMENTALS_GATE", "off")
    monkeypatch.setenv("DB_PATH", "custom.db")
    cfg = load_config(missing)
    assert cfg.paper_trading is False and cfg.usdinr == 91.5
    assert cfg.in_max_open_trades == 7 and cfg.signal_sma_days == 100
    assert cfg.watch_extra is True and cfg.fundamentals_gate is False
    assert cfg.db_path == "custom.db"


def test_load_config_reads_dotenv_file(tmp_path, monkeypatch):
    """load_config actually loads the .env file at the given path."""
    from friday.config import load_config

    for k in ("USDINR", "PAPER_TRADING"):
        monkeypatch.delenv(k, raising=False)
    env_file = tmp_path / "test.env"
    env_file.write_text("USDINR=95.25\nPAPER_TRADING=false\n", encoding="utf-8")
    cfg = load_config(str(env_file))
    assert cfg.usdinr == 95.25 and cfg.paper_trading is False


def test_report_build_report_and_summary():
    """report.build_report: summary counts, per-market cost lines, empty-trades path."""
    from friday.report import build_report, short_summary

    assert short_summary([]) == "No closed trades yet."
    trades = [
        (1, "2026-01-01T10:00:00+00:00", "IN", "RELIANCE", 5, 100.0, 110.0, 50.0, "stop hit long"),
        (2, "2026-01-02T11:00:00+00:00", "IN", "TCS", 2, 200.0, 190.0, -20.0, "target hit"),
        (3, "2026-01-03T12:00:00+00:00", "US", "AAPL", 1, 150.0, 160.0, 10.0, "manual exit"),
    ]
    summary = short_summary(trades)
    assert summary.startswith("3 trades, 2 winners (67%)") and "net +40.00" in summary
    out = build_report(trades, lambda m: 0.0025 if m == "IN" else 0.001, "PORTFOLIO-HERE")
    assert "FRIDAY paper-trading report" in out
    assert "IN (round-trip cost 0.25%)" in out and "US (round-trip cost 0.10%)" in out
    assert "RELIANCE" in out and "manual exit" in out and "PORTFOLIO-HERE" in out
    assert "Nothing here is investment advice" in out
    assert "No closed trades yet." in build_report([], lambda m: 0.0, "P")


def test_report_command_prints_report(cfg, db, engine, capsys):
    """`main.py report` prints the empty report, then the seeded trade's report."""
    import main

    main.cmd_report(cfg, db, None, engine)
    assert "No closed trades yet." in capsys.readouterr().out
    db.record_trade("IN", "RELIANCE", 1, 100.0, 110.0, 10.0, "seed")
    main.cmd_report(cfg, db, None, engine)
    out = capsys.readouterr().out
    assert "FRIDAY paper-trading report" in out and "RELIANCE" in out


def test_digest_open_positions_section(cfg, db, engine):
    """build_digest positions: priced gains per currency (₹/$/£) and the no-price branch."""
    from friday.digest import build_digest
    from friday.models import Market

    engine.submit(intent(qty=5, price=100.0, stop=95.0))  # IN RELIANCE, no price yet
    assert "(no price yet)" in build_digest(db, cfg, engine)
    db.record_prices("IN", {"RELIANCE": 105.0})
    engine.submit(intent(market=Market.US, sym="AAPL", qty=5, price=100.0, stop=95.0))
    db.record_prices("US", {"AAPL": 105.0})
    engine.submit(intent(market=Market.UK, sym="VOD", qty=5, price=10.0, stop=9.6))
    db.record_prices("UK", {"VOD": 11.0})
    engine.submit(intent(market=Market.CRYPTO, sym="BTC", qty=1, price=100.0, stop=96.0))
    text = build_digest(db, cfg, engine)
    assert "₹+25.00" in text
    assert "$+25.00" in text
    assert "£+5.00" in text
    assert "CRYPTO BTC" in text and "(no price yet)" in text


def test_scheduler_wait_seconds_clamps():
    """_wait_seconds: 20s idle ceiling, exact waits, 0.05 floor, run-at-open priority."""
    from friday.scheduler import Job, Scheduler

    sch = Scheduler()
    assert sch._wait_seconds(now=1000.0) == 20.0
    sch.add(Job("j", lambda: "ran", 100.0, last_run=1000.0))
    assert sch._wait_seconds(now=1000.0) == 20.0
    assert sch._wait_seconds(now=1095.0) == 5.0
    assert sch._wait_seconds(now=2000.0) == 0.05
    sch.add(Job("o", lambda: "ran", 60.0, run_at_open=True))
    assert sch._wait_seconds(now=2000.0) == 0.05


def test_rss_fallback_parses_feed(monkeypatch):
    """_rss_fallback: titles/publishers parsed, empty titles skipped, count capped."""
    from friday.agents.news import _rss_fallback

    xml = (b"<rss><channel>"
           b"<item><title>  Markets rally  </title><source>Yahoo Finance</source></item>"
           b"<item><title></title><source>SkipMe</source></item>"
           b"<item><title>Second story</title></item>"
           b"</channel></rss>")

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return xml

    seen = {}

    def fake_urlopen(url, timeout=None):
        seen["url"] = url
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = _rss_fallback("AAPL", 3)
    assert "AAPL" in seen["url"]
    assert out == [
        {"title": "Markets rally", "publisher": "Yahoo Finance", "age_min": None},
        {"title": "Second story", "publisher": "yahoo", "age_min": None},
    ]


def test_rss_fallback_failure_returns_empty(monkeypatch):
    """_rss_fallback: a network failure degrades to no headlines, never an exception."""
    from friday.agents.news import _rss_fallback

    def boom(url, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert _rss_fallback("AAPL", 3) == []


def test_get_headlines_maps_symbol_and_region(monkeypatch):
    """get_headlines maps (market, symbol) to the Yahoo symbol/region yf_news expects."""
    from friday.agents import news as news_mod
    from friday.models import Market
    from friday.watchlist import yf_symbol

    calls = []

    def stub(symbol, n, region):
        calls.append((symbol, n, region))
        return [{"title": "stubbed"}]

    monkeypatch.setattr(news_mod, "yf_news", stub)
    assert news_mod.get_headlines(Market.IN, "RELIANCE", 5) == [{"title": "stubbed"}]
    assert calls == [(yf_symbol(Market.IN, "RELIANCE"), 5, news_mod._REGION["IN"])]


def test_chat_command_profit_alerts_stoploss_status(cfg, db, engine):
    """Chat commands: profit lines, alerts empty/seeded, stop-loss empty/seeded, status."""
    from friday.api import LocalSource

    src = LocalSource(cfg, db, engine, live=True)
    assert "today's P&L:" in src.command("profit")
    assert "No recent warnings" in src.command("alerts")
    assert "No open stops." in src.command("stop loss")
    assert "FRIDAY running" in src.command("status")
    engine.submit(intent(qty=5, price=100.0, stop=95.0))
    assert "IN RELIANCE: 95.00" in src.command("stop loss")
    db.log("warn", "careful now")
    assert "careful now" in src.command("alerts")


def test_assistant_agents_reply(cfg, db, engine):
    """Assistant 'agents': empty-records message, then grouped ok rows from agent state."""
    from friday.api import LocalSource
    from friday.assistant import Assistant

    src = LocalSource(cfg, db, engine, live=True)
    asst = Assistant(src.snapshot, src.command, src.briefing, src.why, lambda: "", lambda: None)
    assert asst.ask("agents") == "No agent run records yet."
    db.set_state_json("agent:IN-data",
                      {"ok": True, "runs": 3, "errors": 0, "last_run": "2026-12-31T10:00:00+00:00"})
    reply = asst.ask("agents")
    assert "IN-data" in reply and "3 runs" in reply and "ok" in reply


def test_appstate_touch_persists_last_active(tmp_path):
    """AppState.touch stamps last_active and persists it across reloads."""
    from friday.appstate import AppState

    path = str(tmp_path / "state.json")
    st = AppState(path)
    assert st.last_active == ""
    st.touch()
    assert st.last_active
    assert AppState(path).last_active == st.last_active
