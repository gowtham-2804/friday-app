"""Weekly digest: was FRIDAY running, what traded, what's open, sentiment progress."""

from __future__ import annotations

from datetime import date, timedelta

from .config import Config
from .db import DB
from .models import Market
from .sentiment_check import analyse, observations


def build_digest(db: DB, cfg: Config, engine) -> str:
    today = date.today()
    week_ago = today - timedelta(days=7)
    lines = [f"FRIDAY weekly report: week to {today.strftime('%d %b')}", ""]

    # 1. Running gaps: trading days with price data in the last 7 days
    lines.append("Was FRIDAY running? (trading days with price data in the last 7 days)")
    for m in Market:
        rows = db._query(
            "SELECT DISTINCT substr(ts,1,10) AS d FROM prices WHERE market=? AND ts >= ? ORDER BY d",
            (m.value, week_ago.isoformat()))
        have = {r["d"] for r in rows}
        if m == Market.CRYPTO:
            trading_days = []  # crypto trades every day of the week
            d = week_ago
            while d <= today:
                trading_days.append(d.isoformat())
                d += timedelta(days=1)
        else:
            trading_days = []
            d = week_ago
            while d <= today:
                if d.weekday() < 5:
                    trading_days.append(d.isoformat())
                d += timedelta(days=1)
        missing = [f"{_pretty(d)}" for d in trading_days if d not in have]
        have_count = len(set(have) & set(trading_days)) if trading_days else len(have)
        lines.append(f"  {m.value}: {have_count} of {len(trading_days) if trading_days else len(have)}  "
                     f"missing: {', '.join(missing) if missing else 'none'}")
    lines.append("  Gaps mean the laptop was off or asleep (or it was a market holiday). "
                 "Gaps slow down the experiment.")
    lines.append("")

    # 2. Trades closed this week
    trades = db._query("SELECT symbol, qty, entry, exit, pnl, reason FROM trades WHERE ts >= ? ORDER BY id",
                       (week_ago.isoformat(),))
    lines.append("Paper trades closed this week:")
    if not trades:
        lines.append("  none (normal: the rules are cautious)")
    else:
        for t in trades:
            lines.append(f"  {t['symbol']} x{t['qty']}  entry {t['entry']:.2f}  exit {t['exit']:.2f}  "
                         f"P&L {t['pnl']:+.2f}  {t['reason'][:60]}")
    lines.append("")

    # 3. Open positions
    lines.append("Open paper positions:")
    any_pos = False
    for m in Market:
        broker = engine.brokers.get(m)
        if broker is None:
            continue
        for sym, p in broker.get_positions().items():
            prices = db.last_prices(m.value)
            last = prices.get(sym)
            if last is None:
                lines.append(f"  {m.value} {sym} x{p.qty:g} bought {p.avg_price:.2f} (no price yet)")
                any_pos = True
                continue
            gain = p.qty * (last - p.avg_price)
            if m == Market.IN:
                cur = "₹"
            elif m == Market.UK:
                cur = "£"
            else:
                cur = "$"
            lines.append(f"  {m.value} {sym} x{p.qty:g} bought {p.avg_price:.2f}, last {last:.2f} "
                         f"({cur}{gain:+,.2f})")
            any_pos = True
    if not any_pos:
        lines.append("  none")
    lines.append("")

    # 4. Sentiment experiment
    obs = observations(db.sentiment_rows(), db.first_price_rows())
    rep = analyse(obs)
    bull = rep["bullish"]
    bear = rep["bearish"]
    lines.append("Sentiment experiment (the one open question):")
    lines.append(f"  {rep['observations']} observations over {rep['days']} day(s). "
                 f"Bullish cases {bull[0]}/{bull[0] + bull[1]}, bearish cases {bear[0]}/{bear[0] + bear[1]}.")
    if bull[0] + bull[1] < 30 or bear[0] + bear[1] < 30:
        lines.append("  TOO FEW to conclude anything. Strong scores are uncommon, so expect this "
                     "to take weeks of running FRIDAY on trading days.")
    else:
        lines.append("  Enough data to look at: check `python main.py sentiment-check` for accuracy.")
    lines.append("")

    # 5. Critical alerts
    crit = db._query("SELECT COUNT(*) AS n FROM events WHERE level='critical' AND ts >= ?",
                     (week_ago.isoformat(),))
    n = crit[0]["n"] if crit else 0
    lines.append(f"Critical alerts this week: {n}")
    lines.append("")
    lines.append("Paper trading only. Nothing here is investment advice.")
    return "\n".join(lines)


def _pretty(day: str) -> str:
    try:
        return date.fromisoformat(day).strftime("%a %d %b")
    except ValueError:
        return day
