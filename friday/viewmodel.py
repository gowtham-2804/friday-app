"""Shared view-model for the FRIDAY app window and the browser dashboard.

Both UIs render the same ``ui`` dict, built here from the live engine/DB
(or, for an older remote server, best-effort from the legacy snapshot keys).
Money and percentages are pre-formatted strings here so the tkinter window
and the JavaScript dashboard always show identical numbers — formatted the
way the trading-desk photos show them:

- Unrealised: ``+₹7,354.20`` / ``-$0.80`` (IN=₹, US/CRYPTO=$, UK=£)
- Above stop: ``(price - stop) / price`` as a percent, e.g. ``16.15%``
- Prices: plain numbers, trailing zeros trimmed (``2233.0``, ``230.46``)

Everything returned is JSON-safe so ``python main.py serve`` can ship it to
the remote app window and the browser dashboard unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime

from .db import today_utc

MARKET_ORDER = ("IN", "US", "CRYPTO", "UK")
MARKET_LABELS = {
    "IN": "India (NSE)",
    "US": "US (NYSE)",
    "CRYPTO": "Crypto (24/7)",
    "UK": "UK (LSE)",
}
CURRENCIES = {"IN": "₹", "US": "$", "CRYPTO": "$", "UK": "£"}


# --------------------------------------------------------------------- formats

def currency_for(market: str) -> str:
    return CURRENCIES.get(str(market).upper(), "$")


def fmt_price(v) -> str:
    """Plain price: '2233.0', '2583.2', '230.46', '-' when unknown."""
    if v is None:
        return "-"
    try:
        s = f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "-"
    if "." in s:
        s = s.rstrip("0")
        if s.endswith("."):
            s += "0"
    return s


def fmt_money(market: str, v, signed: bool = True) -> str:
    """Signed money in the market's currency: '+₹7,354.20', '-$0.80'."""
    if v is None:
        return "-"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "-"
    sign = ""
    if signed:
        sign = "-" if v < 0 else "+"
    return f"{sign}{currency_for(market)}{abs(v):,.2f}"


def fmt_pct(v, digits: int = 2) -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):.{digits}f}%"
    except (TypeError, ValueError):
        return "-"


def above_stop_pct(last, stop):
    """Percent the price sits above its stop-loss: (last-stop)/last*100."""
    if not last or not stop:
        return None
    try:
        last = float(last)
        stop = float(stop)
    except (TypeError, ValueError):
        return None
    if last == 0:
        return None
    return (last - stop) / last * 100.0


def fmt_ts(ts) -> str:
    """'2026-10-23T10:34:00+00:00' -> '23 Oct 16:04' in LOCAL time.

    Stored timestamps are UTC; slicing them raw made the app show UTC
    (e.g. an Indian user saw 13:49 for 19:19 IST and wondered why the
    India agents said "market closed"). Convert to local time first.
    """
    s = str(ts or "")
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return s[5:16].replace("T", " ") if len(s) >= 16 else (s or "-")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%d %b %H:%M")


def human_gap(seconds: float) -> str:
    """Human gap like the welcome-back line: '13 h 16 min'."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    if h:
        return f"{h} h {m} min"
    if m:
        return f"{m} min"
    return f"{seconds} s"


def fit_window_size(screen_w, screen_h, want_w=1100, want_h=760, margin=24):
    """Clamp the app window size so it always fits on screen.

    A fixed 1100x760 window can extend below a scaled/small display,
    pushing the pinned chat command box off-screen where it cannot be
    typed in. Never return more than the screen minus ``margin`` (and
    never absurdly small either).
    """
    w = min(want_w, max(240, int(screen_w) - margin))
    h = min(want_h, max(200, int(screen_h) - margin))
    return w, h


# ------------------------------------------------------------------------ rows

def position_rows(positions: dict, last_prices: dict) -> list[dict]:
    """Flatten {market: {symbol: {qty, avg_price, stop}}} into table rows."""
    rows = []
    for market in MARKET_ORDER:
        syms = (positions or {}).get(market) or {}
        for sym in sorted(syms):
            p = syms[sym] or {}
            qty = p.get("qty", 0)
            avg = p.get("avg_price")
            stop = p.get("stop")
            last = (last_prices or {}).get(f"{market}:{sym}")
            if last is None and avg is not None:
                last = None  # no live price yet: show '-', never fake its avg
            unreal = None
            if last is not None and avg is not None:
                unreal = float(qty) * (float(last) - float(avg))
            above = above_stop_pct(last, stop)
            rows.append({
                "market": market,
                "symbol": sym,
                "qty": float(qty) if qty is not None else 0.0,
                "qty_fmt": f"{float(qty):g}" if qty is not None else "-",
                "avg_price": float(avg) if avg is not None else None,
                "avg_fmt": fmt_price(avg),
                "last": float(last) if last is not None else None,
                "last_fmt": fmt_price(last),
                "stop": float(stop) if stop is not None else None,
                "stop_fmt": fmt_price(stop),
                "above_stop_pct": above,
                "above_stop_fmt": fmt_pct(above),
                "unrealized": unreal,
                "unrealized_fmt": fmt_money(market, unreal),
                "protected": stop is not None,
                "up": None if unreal is None else unreal >= 0,
            })
    return rows


# Agents are arranged by the market they belong to: India, US, UK, Crypto,
# then the shared/core agents (heartbeat, core-alive, ...) that serve all markets.
AGENT_MARKET_ORDER = ("IN", "US", "UK", "CRYPTO")
AGENT_GROUP_LABELS = {
    "IN": "India (IN)",
    "US": "US (US)",
    "UK": "UK (UK)",
    "CRYPTO": "Crypto (CRYPTO)",
    "SHARED": "Shared / core",
}


def agent_market(name: str) -> str:
    """Market code an agent belongs to, from its 'IN-data' style name prefix."""
    prefix = str(name).split("-", 1)[0].upper()
    return prefix if prefix in AGENT_MARKET_ORDER else "SHARED"


def agents_rows(agents: dict) -> list[dict]:
    """Agent rows grouped/ordered by market: IN, US, UK, CRYPTO, then shared."""
    rows = []
    for name in (agents or {}):
        val = agents.get(name) or {}
        if not isinstance(val, dict):
            val = {}
        ok = bool(val.get("ok"))
        market = agent_market(name)
        rows.append({
            "name": name,
            "market": market,
            "group": AGENT_GROUP_LABELS[market],
            "ok": ok,
            "status": "ok" if ok else "errors",
            "runs": val.get("runs", "-"),
            "last_run": fmt_ts(val.get("last_run") or val.get("ts")),
            "detail": str(val.get("detail") or val.get("last_error") or "")[:160],
            "errors": val.get("errors", 0),
            "skipped": val.get("skipped", 0),
        })
    order = {code: i for i, code in enumerate((*AGENT_MARKET_ORDER, "SHARED"))}
    rows.sort(key=lambda r: (order[r["market"]], str(r["name"]).casefold()))
    return rows


def summary_sentence(pos_rows: list[dict], agent_rows: list[dict], kill_switch) -> str:
    """The overview line: '2 open position(s), 2 protected by a stop-loss. …'"""
    n = len(pos_rows)
    protected = sum(1 for r in pos_rows if r.get("protected"))
    text = f"{n} open position(s), {protected} protected by a stop-loss."
    total = len(agent_rows)
    if total == 0:
        text += " No agent runs recorded yet."
    else:
        healthy = sum(1 for a in agent_rows if a.get("ok"))
        if healthy == total:
            text += f" All {total} agents are healthy."
        else:
            text += f" {healthy} of {total} agents healthy, {total - healthy} with errors."
    if kill_switch:
        text += " KILL SWITCH ON — no new buys."
    else:
        text += " Kill switch off."
    return text


def sentiment_experiment(db) -> dict:
    """Progress bars for the overview: cases collected toward 30 of each."""
    bull = bear = 0
    try:
        from .sentiment_check import analyse, observations

        rep = analyse(observations(db.sentiment_rows(), db.first_price_rows()))
        bull = sum(rep["bullish"])
        bear = sum(rep["bearish"])
    except Exception:  # noqa: BLE001
        bull = bear = 0
    closed = 0
    try:
        closed = len(db.all_trades())
    except Exception:  # noqa: BLE001
        closed = 0
    target = 30
    status = ("enough evidence — run: python main.py sentiment-check"
              if bull >= target and bear >= target else "collecting evidence")
    return {
        "bullish_cases": bull,
        "bearish_cases": bear,
        "closed_trades": closed,
        "target": target,
        "status_text": status,
    }


def _count(db, table: str) -> int:
    try:
        rows = db._query(f"SELECT COUNT(*) AS n FROM {table}")
        return int(rows[0]["n"]) if rows else 0
    except Exception:  # noqa: BLE001
        return 0


# ----------------------------------------------------------------------- build

def build_ui(cfg, db, engine, base: dict, experiment: dict | None = None) -> dict:
    """Full UI dict from the live config/DB/engine plus the legacy snapshot.

    Each section is guarded separately: a scoreboard hiccup must never take
    the positions table down with it.
    """
    from .analytics import performance_vs_hold, portfolio_snapshot, trade_journal
    from .models import Market
    from .scheduler import is_open, next_open

    pos_rows = position_rows(base.get("positions") or {}, base.get("last_prices") or {})
    agent_rows = agents_rows(base.get("agents") or {})

    try:
        port = portfolio_snapshot(cfg, db, engine)
        port_markets = port.get("markets") or {}
    except Exception:  # noqa: BLE001
        port_markets = {}

    today = datetime.now(UTC).date().isoformat()
    try:
        todays_trades = db.trades_on(today)
    except Exception:  # noqa: BLE001
        todays_trades = []

    markets = []
    for code in MARKET_ORDER:
        m = Market(code)
        st = port_markets.get(m) or {}
        rows = [r for r in pos_rows if r["market"] == code]
        unreal_vals = [r["unrealized"] for r in rows if r["unrealized"] is not None]
        unrealized = sum(unreal_vals) if unreal_vals else None
        closed = [t for t in todays_trades if str(t[2]) == code]
        closed_net = sum(float(t[7]) for t in closed)
        try:
            open_now = is_open(m)
        except Exception:  # noqa: BLE001
            open_now = code == "CRYPTO"
        if code == "CRYPTO":
            open_text = "market OPEN · 24/7"
        elif open_now:
            open_text = "market OPEN"
        else:
            nxt = None
            try:
                nxt = next_open(m)
            except Exception:  # noqa: BLE001
                nxt = None
            open_text = (f"market CLOSED · next {nxt.astimezone().strftime('%a %d %b %H:%M')}"
                         if nxt else "market CLOSED")
        day_pnl = st.get("day_pnl")
        markets.append({
            "code": code,
            "label": MARKET_LABELS[code],
            "currency": currency_for(code),
            "open": open_now,
            "open_text": open_text,
            "unrealized": unrealized,
            "unrealized_fmt": fmt_money(code, unrealized if unrealized is not None else (0.0 if not rows else None)),
            "day_pnl": float(day_pnl) if day_pnl is not None else None,
            "day_pnl_fmt": fmt_money(code, day_pnl),
            "n_positions": len(rows),
            "n_protected": sum(1 for r in rows if r["protected"]),
            "closed_today": len(closed),
            "closed_net": closed_net,
            "closed_net_fmt": fmt_money(code, closed_net),
        })

    try:
        scoreboard = [{
            "market": p["market"],
            "label": MARKET_LABELS.get(p["market"], p["market"]),
            "friday_pnl": p["friday_pnl"],
            "friday_pnl_fmt": fmt_money(p["market"], p["friday_pnl"]),
            "benchmark_pct": p["benchmark_pct"],
            "benchmark_fmt": fmt_pct(p["benchmark_pct"], digits=2),
            "n_symbols": p["n_symbols"],
        } for p in performance_vs_hold(cfg, db, engine, days=30)]
    except Exception:  # noqa: BLE001
        scoreboard = []

    try:
        jr = trade_journal(cfg, db, since_days=30)
        pf = jr.get("profit_factor")
        journal = {
            "trades": jr.get("trades", 0),
            "wins": jr.get("wins", 0),
            "losses": jr.get("losses", 0),
            "win_rate": jr.get("win_rate", 0.0),
            "win_rate_fmt": f"{jr.get('win_rate', 0.0):.0f}%",
            "profit_factor": pf,
            "profit_factor_fmt": (f"{pf:.2f}" if pf is not None
                                  else ("inf" if jr.get("trades") else "-")),
            "per_market": [{
                "market": code,
                "label": MARKET_LABELS.get(code, code),
                "trades": (jr.get("per_market") or {}).get(code, {}).get("trades", 0),
                "wins": (jr.get("per_market") or {}).get(code, {}).get("wins", 0),
                "win_rate_fmt": (f"{(jr.get('per_market') or {}).get(code, {}).get('wins', 0) / (jr.get('per_market') or {}).get(code, {}).get('trades', 1) * 100:.0f}%"
                                 if (jr.get("per_market") or {}).get(code, {}).get("trades") else "-"),
                "pnl": (jr.get("per_market") or {}).get(code, {}).get("pnl", 0.0),
                "pnl_fmt": fmt_money(code, (jr.get("per_market") or {}).get(code, {}).get("pnl", 0.0)),
            } for code in MARKET_ORDER],
        }
    except Exception:  # noqa: BLE001
        journal = {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
                   "win_rate_fmt": "-", "profit_factor": None, "profit_factor_fmt": "-",
                   "per_market": []}

    exp = experiment if experiment is not None else sentiment_experiment(db)
    counts = {
        "orders": _count(db, "orders"),
        "trades": _count(db, "trades"),
        "alerts": len(base.get("alerts") or []),
    }
    return {
        "watching": base.get("watching", "this PC"),
        "paper": bool(base.get("paper", getattr(cfg, "paper_trading", True))),
        "alive": base.get("alive"),
        "kill_switch": base.get("kill_switch", False),
        "halted": base.get("halted", False),
        "markets": markets,
        "positions": pos_rows,
        "agents": agent_rows,
        "agents_healthy": sum(1 for a in agent_rows if a["ok"]),
        "agents_total": len(agent_rows),
        "summary": summary_sentence(pos_rows, agent_rows, base.get("kill_switch", False)),
        "sentiment_experiment": exp,
        "scoreboard": scoreboard,
        "journal": journal,
        "counts": counts,
        "updated": datetime.now().strftime("%d %b %H:%M"),
    }


def ui_from_snapshot(snap: dict) -> dict:
    """Best-effort UI dict from legacy snapshot keys only (older server).

    Used as a fallback so a new app window still renders against an old
    ``python main.py serve``. Market-open times and the sentiment experiment
    need the DB, so they show neutral placeholders rather than fake numbers.
    """
    snap = snap or {}
    pos_rows = position_rows(snap.get("positions") or {}, snap.get("last_prices") or {})
    agent_rows = agents_rows(snap.get("agents") or {})
    markets = []
    for code in MARKET_ORDER:
        rows = [r for r in pos_rows if r["market"] == code]
        vals = [r["unrealized"] for r in rows if r["unrealized"] is not None]
        unrealized = sum(vals) if vals else None
        markets.append({
            "code": code,
            "label": MARKET_LABELS[code],
            "currency": currency_for(code),
            "open": None,
            "open_text": "market —",
            "unrealized": unrealized,
            "unrealized_fmt": fmt_money(code, unrealized if unrealized is not None else (0.0 if not rows else None)),
            "day_pnl": None,
            "day_pnl_fmt": fmt_money(code, None),
            "n_positions": len(rows),
            "n_protected": sum(1 for r in rows if r["protected"]),
            "closed_today": 0,
            "closed_net": 0.0,
            "closed_net_fmt": fmt_money(code, 0.0),
        })
    trades = snap.get("trades") or []
    return {
        "watching": snap.get("watching", "this PC"),
        "paper": bool(snap.get("paper", True)),
        "alive": snap.get("alive"),
        "kill_switch": snap.get("kill_switch", False),
        "halted": snap.get("halted", False),
        "markets": markets,
        "positions": pos_rows,
        "agents": agent_rows,
        "agents_healthy": sum(1 for a in agent_rows if a["ok"]),
        "agents_total": len(agent_rows),
        "summary": summary_sentence(pos_rows, agent_rows, snap.get("kill_switch", False)),
        "sentiment_experiment": {
            "bullish_cases": 0, "bearish_cases": 0,
            "closed_trades": len(trades), "target": 30,
            "status_text": "collecting evidence",
        },
        "scoreboard": [],
        "journal": {
            "trades": len(trades), "wins": 0, "losses": 0, "win_rate": 0.0,
            "win_rate_fmt": "-", "profit_factor": None, "profit_factor_fmt": "-",
            "per_market": [],
        },
        "counts": {
            "orders": len(snap.get("orders") or []),
            "trades": len(trades),
            "alerts": len(snap.get("alerts") or []),
        },
        "updated": datetime.now().strftime("%d %b %H:%M"),
    }


# --------------------------------------------------------------------- day P&L

def today_pnl(db) -> dict:
    """Per-market day P&L recorded by the pnl-report agents for today.

    core._pnl_report_job stores {realized, unrealized, total} (market
    currency) under pnl:<MARKET>:<date> every 10 minutes. Markets with
    no record yet (core just started) are omitted. Values are plain
    numbers so `serve` can ship them unchanged; UIs format them.
    """
    today = today_utc().isoformat()
    out = {}
    for m in MARKET_ORDER:
        rec = db.get_state_json(f"pnl:{m}:{today}") or {}
        if not isinstance(rec, dict) or "total" not in rec:
            continue
        try:
            out[m] = {
                "realized": float(rec.get("realized", 0) or 0),
                "unrealized": float(rec.get("unrealized", 0) or 0),
                "total": float(rec.get("total", 0) or 0),
            }
        except (TypeError, ValueError):
            continue
    return out
