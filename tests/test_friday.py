"""FRIDAY core tests: risk engine, paper broker, storage, scheduler, analysis.

Runs offline (no network): synthetic data only.
"""

from datetime import datetime, timezone

import pandas as pd
import pytest

from friday.agents.signal_agent import backtest, robust, sweep
from friday.config import Config
from friday.db import DB
from friday.digest import build_digest
from friday.engine import Engine
from friday.lock import SingleInstance
from friday.models import Market, OrderIntent, Side
from friday.notify import Notifier
from friday.brokers.paper import PaperBroker
from friday.scheduler import is_open
from friday.sentiment_check import analyse, format_report, observations
from friday.lab import default_configs, index_reference, lab
from friday.telegram import portfolio_text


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
    brokers = {Market.IN: PaperBroker("test-in", db), Market.US: PaperBroker("test-us", db),
               Market.CRYPTO: PaperBroker("test-crypto", db), Market.UK: PaperBroker("test-uk", db)}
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
    for i, sym in enumerate(["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]):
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


def test_daily_loss_halt(cfg, db):
    notifier = StubNotifier(db)
    broker = PaperBroker("loss-in", db)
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
        except Exception as e:  # would fail with check_same_thread=True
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
    sunday = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)  # 2026-12-27 is a Sunday
    assert is_open(Market.IN, sunday) is False
    saturday = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    assert is_open(Market.US, saturday) is False
    # a weekday mid-session: 2026-12-28 is a Monday
    monday_open = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)   # 09:30 IST
    assert is_open(Market.IN, monday_open) is True
    monday_late = datetime(2026, 12, 28, 11, 0, tzinfo=timezone.utc)  # 16:30 IST, closed
    assert is_open(Market.IN, monday_late) is False
    monday_et = datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)   # 09:00 ET, pre-open
    assert is_open(Market.US, monday_et) is False
    monday_mid = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)  # 10:00 ET, open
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
    for i in range(days):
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


# -------------------------------------------------------------------------- roster

from friday.core import build_scheduler  # noqa: E402
from friday.watchlist import WATCHLIST, WATCH_EXTRA, all_watch, yf_symbol  # noqa: E402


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
    """17 agents per market across IN/US/CRYPTO/UK plus shared agents = 72 total."""
    sch, _ = _scheduler(cfg, db, engine)
    names = [j.name for j in sch.jobs]
    assert len(names) == len(set(names)), "agent names must be unique"
    assert 70 <= len(names) <= 80
    for m in Market:
        market_jobs = [n for n in names if n.startswith(f"{m.value}-")]
        assert len(market_jobs) == 17, f"{m.value} should have 17 agents, got {len(market_jobs)}"
    assert "heartbeat" in names and "core-alive" in names
    assert "risk-monitor" in names and "weekly-digest" in names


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
    tue_open = _dt.datetime(2026, 6, 2, 9, 0, tzinfo=_dt.timezone.utc)  # 10:00 London
    assert is_open(Market.UK, now=tue_open)
    sat = _dt.datetime(2026, 6, 6, 9, 0, tzinfo=_dt.timezone.utc)  # Saturday London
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
