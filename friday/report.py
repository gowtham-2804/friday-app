"""Trading report: closed trades, win rate, costs, and the current portfolio."""

from __future__ import annotations


def short_summary(trades: list[tuple], cost_in: float, cost_us: float) -> str:
    if not trades:
        return "No closed trades yet."
    wins = sum(1 for t in trades if float(t[7]) > 0)
    total = sum(float(t[7]) for t in trades)
    return (f"{len(trades)} trades, {wins} winners ({wins / len(trades) * 100:.0f}%), "
            f"net {total:+,.2f}")


def build_report(trades: list[tuple], cost_in: float, cost_us: float, portfolio: str) -> str:
    lines = ["FRIDAY paper-trading report", "=" * 40, ""]
    lines.append(short_summary(trades, cost_in, cost_us))
    lines.append("")
    if trades:
        by_market: dict[str, list[tuple]] = {}
        for t in trades:
            by_market.setdefault(t[2], []).append(t)
        for m, rows in by_market.items():
            cost_pct = (cost_in if m == "IN" else cost_us) * 100
            lines.append(f"{m} (round-trip cost {cost_pct:.2f}%)")
            for t in rows:
                ts, sym, qty, entry, exit, pnl, reason = str(t[1])[:16], t[3], t[4], t[5], t[6], t[7], t[8]
                lines.append(f"  {ts}  {sym:11} x{qty:<5}  entry {entry:>9.2f}  exit {exit:>9.2f}  "
                             f"P&L {pnl:>+10.2f}  {reason[:50]}")
            lines.append("")
    lines.append("Current portfolio")
    lines.append("-" * 40)
    lines.append(portfolio)
    lines.append("")
    lines.append("Paper trading only. Nothing here is investment advice.")
    return "\n".join(lines)
