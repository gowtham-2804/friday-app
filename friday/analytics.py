"""Portfolio analytics and trade journal.

Pure reporting over the SQLite database: position valuation across markets,
performance vs a buy-and-hold benchmark, win rate / expectancy of the trade
journal, per-symbol breakdown and a per-market risk summary. No trading here —
the engine and brokers own the money; this module only reads.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from .config import Config
from .db import DB, today_utc
from .models import Market


def _pct(part: float, whole: float) -> float:
    return (part / whole * 100.0) if whole else 0.0


def portfolio_snapshot(cfg: Config, db: DB, engine) -> dict:
    """Current holdings: total value, per-market split, day P&L and exposure."""
    positions: dict[Market, dict] = {}
    for m in Market:
        broker = engine.brokers.get(m)
        if broker is None:
            positions[m] = {"positions": {}, "value": 0.0, "cost": 0.0, "day_pnl": 0.0}
            continue
        pos = broker.get_positions()
        prices = db.last_prices(m.value)
        value = cost = 0.0
        for sym, p in pos.items():
            last = prices.get(sym)
            val = p.qty * last if last is not None else p.qty * p.avg_price
            value += val
            cost += p.qty * p.avg_price
        positions[m] = {
            "positions": {sym: {"qty": p.qty, "avg_price": p.avg_price,
                                "last": prices.get(sym), "value": p.qty * prices[sym] if sym in prices else None}
                           for sym, p in pos.items()},
            "value": value,
            "cost": cost,
            "day_pnl": broker.day_pnl(),
        }

    total_value = sum(v["value"] for v in positions.values())
    total_cost = sum(v["cost"] for v in positions.values())
    return {
        "markets": positions,
        "total_value": total_value,
        "total_cost": total_cost,
        "total_unrealized": total_value - total_cost,
        "total_day_pnl": sum(v["day_pnl"] for v in positions.values()),
        "n_positions": sum(len(v["positions"]) for v in positions.values()),
        "as_of": datetime.now().isoformat(timespec="seconds"),
    }


def trade_journal(cfg: Config, db: DB, since_days: int = 30) -> dict:
    """Closed-trade stats over the last `since_days` days, per symbol and overall."""
    since = (today_utc() - timedelta(days=since_days)).isoformat()
    # The trades table only holds closed round-trips (pnl exists only on exit).
    rows = db._query(
        "SELECT market, symbol, qty, exit, pnl, reason, ts FROM trades "
        "WHERE substr(ts,1,10) >= ?", (since,))

    wins = [r for r in rows if float(r["pnl"]) > 0]
    losses = [r for r in rows if float(r["pnl"]) <= 0]
    total_pnl = sum(float(r["pnl"]) for r in rows)
    n = len(rows)
    gross_win = sum(float(r["pnl"]) for r in wins)
    gross_loss = abs(sum(float(r["pnl"]) for r in losses))
    # profit factor: gross profit / gross loss. Infinite (None) when there are
    # no losses to divide by — shown as 'inf' in the report.
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else None

    per_symbol: dict[str, dict] = {}
    for r in rows:
        key = r["symbol"]
        st = per_symbol.setdefault(key, {"market": r["market"], "trades": 0,
                                         "wins": 0, "pnl": 0.0})
        st["trades"] += 1
        st["pnl"] += float(r["pnl"])
        if float(r["pnl"]) > 0:
            st["wins"] += 1

    per_market: dict[str, dict] = {}
    for r in rows:
        st = per_market.setdefault(r["market"], {"trades": 0, "wins": 0, "pnl": 0.0})
        st["trades"] += 1
        st["pnl"] += float(r["pnl"])
        if float(r["pnl"]) > 0:
            st["wins"] += 1

    return {
        "since": since,
        "period_days": since_days,
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": _pct(len(wins), n),
        "total_pnl": total_pnl,
        "avg_pnl": total_pnl / n if n else 0.0,
        "avg_win": sum(float(r["pnl"]) for r in wins) / len(wins) if wins else 0.0,
        "avg_loss": sum(float(r["pnl"]) for r in losses) / len(losses) if losses else 0.0,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "profit_factor": profit_factor,
        "per_symbol": per_symbol,
        "per_market": per_market,
        "recent": [{"ts": r["ts"], "market": r["market"], "symbol": r["symbol"],
                    "qty": float(r["qty"]), "price": float(r["exit"]),
                    "pnl": float(r["pnl"]), "reason": r["reason"]} for r in rows[-10:]],
    }


def performance_vs_hold(cfg: Config, db: DB, engine, days: int = 30) -> list[dict]:
    """FRIDAY's realized+unrealized P&L vs a buy-and-hold benchmark, per market.

    The benchmark is the average price move of the traded symbols over the
    window (start-of-window close to the last stored close), scaled to the
    paper capital FRIDAY is running with for that market.
    """
    since = (today_utc() - timedelta(days=days)).isoformat()
    out = []
    for m in Market:
        broker = engine.brokers.get(m)
        unreal = broker.day_pnl() if broker else 0.0
        realized_rows = db._query(
            "SELECT COALESCE(SUM(pnl), 0) AS pnl FROM trades "
            "WHERE market=? AND substr(ts,1,10) >= ?", (m.value, since))
        realized = float(realized_rows[0]["pnl"]) if realized_rows else 0.0
        friday_pnl = realized + unreal
        rows = db._query(
            "SELECT symbol, "
            "(SELECT price FROM prices p2 WHERE p2.market=prices.market "
            "AND p2.symbol=prices.symbol AND substr(p2.ts,1,10) >= ? "
            "ORDER BY p2.id ASC LIMIT 1) AS first, "
            "(SELECT price FROM prices p2 WHERE p2.market=prices.market "
            "AND p2.symbol=prices.symbol ORDER BY p2.id DESC LIMIT 1) AS last "
            "FROM prices WHERE market=? AND substr(ts,1,10) >= ? "
            "GROUP BY symbol", (since, m.value, since))
        moves = [(r["last"] - r["first"]) / r["first"] for r in rows
                 if r["first"] and r["last"] and r["first"] > 0]
        hold_pct = sum(moves) / len(moves) * 100.0 if moves else 0.0
        out.append({"market": m.value, "friday_pnl": friday_pnl,
                    "benchmark_pct": hold_pct, "n_symbols": len(rows)})
    return out


def risk_summary(cfg: Config, db: DB, engine) -> list[dict]:
    """Per-market risk status: position value vs limit, day loss vs limit, halts."""
    out = []
    for m in Market:
        max_pos, _max_open, max_loss = cfg.limits_for(m.value)
        broker = engine.brokers.get(m)
        positions = broker.get_positions() if broker else {}
        value = sum(p.cost() for p in positions.values())
        realized = sum(float(t[7]) for t in db.trades_on(str(today_utc()))
                       if t[2] == m.value)
        unreal = broker.day_pnl() if broker else 0.0
        day_pnl = realized + unreal
        out.append({
            "market": m.value,
            "positions": len(positions),
            "position_value": value,
            "max_position_value": max_pos,
            "position_util": _pct(value, max_pos),
            "day_pnl": day_pnl,
            "max_daily_loss": max_loss,
            "over_limit": day_pnl <= -max_loss if max_loss else False,
        })
    return out


def render(cfg: Config, db: DB, engine, days: int = 30) -> str:
    """Human-readable analytics report for the `analytics` command."""
    snap = portfolio_snapshot(cfg, db, engine)
    jr = trade_journal(cfg, db, since_days=days)
    perf = performance_vs_hold(cfg, db, engine, days)
    risks = risk_summary(cfg, db, engine)

    lines = [f"FRIDAY portfolio analytics — {snap['as_of']}", ""]
    lines.append("PORTFOLIO")
    lines.append(f"  positions: {snap['n_positions']} across {len(snap['markets'])} markets")
    lines.append(f"  total value: {snap['total_value']:,.2f} "
                 f"(cost {snap['total_cost']:,.2f}, unrealised {snap['total_unrealized']:+,.2f})")
    lines.append(f"  day P&L: {snap['total_day_pnl']:+,.2f}")
    for m, st in snap["markets"].items():
        lines.append(f"  {m.value:6s} value {st['value']:>12,.2f}  "
                     f"day {st['day_pnl']:+,.2f}  positions {len(st['positions'])}")

    lines.append("")
    lines.append(f"TRADE JOURNAL (last {jr['period_days']}d)")
    lines.append(f"  trades: {jr['trades']}  wins: {jr['wins']}  losses: {jr['losses']}"
                 f"  win rate: {jr['win_rate']:.1f}%")
    lines.append(f"  total P&L: {jr['total_pnl']:+,.2f}  avg/trade: {jr['avg_pnl']:+,.2f}"
                 f"  avg win: {jr['avg_win']:+,.2f}  avg loss: {jr['avg_loss']:+,.2f}")
    pf = jr.get("profit_factor")
    pf_s = f"{pf:.2f}" if pf is not None else "inf (no losses)"
    lines.append(f"  profit factor: {pf_s}  (gross win {jr['gross_win']:+,.2f} / "
                 f"gross loss {jr['gross_loss']:+,.2f})")
    if jr["per_market"]:
        lines.append("  per market: " + "  ".join(
            f"{k} {v['trades']}t/{v['wins']}w {v['pnl']:+,.2f}" for k, v in jr["per_market"].items()))
    if jr["recent"]:
        lines.append("  recent:")
        for t in jr["recent"]:
            lines.append(f"    {t['ts'][5:16]} {t['market']:6s} "
                         f"{t['symbol']} x{t['qty']:g} @{t['price']:.2f}  P&L {t['pnl']:+,.2f}")

    lines.append("")
    lines.append(f"VS BUY-AND-HOLD ({days}d benchmark window)")
    for p in perf:
        lines.append(f"  {p['market']:6s} FRIDAY P&L {p['friday_pnl']:+,.2f}  "
                     f"benchmark {p['benchmark_pct']:+.2f}%  ({p['n_symbols']} symbols)")

    lines.append("")
    lines.append("RISK STATUS")
    for r in risks:
        flag = "  OVER DAILY LIMIT" if r["over_limit"] else ""
        lines.append(f"  {r['market']:6s} {r['positions']} pos, value "
                     f"{r['position_value']:,.2f} / {r['max_position_value']:,.2f} "
                     f"({r['position_util']:.0f}%), day {r['day_pnl']:+,.2f} / "
                     f"-{r['max_daily_loss']:,.2f}{flag}")
    return "\n".join(lines)
