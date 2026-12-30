"""Sentiment experiment: does yesterday's sentiment predict tomorrow's move?

Compares each sentiment observation with the next trading day's price move and
counts how often bullish/bearish calls were right. Needs at least 30 of each
kind before it claims anything.
"""

from __future__ import annotations


def observations(sentiment_rows: list[tuple], first_price_rows: list[tuple]) -> list[dict]:
    """One observation per (sentiment day, market, symbol): sentiment score and
    the next day's price move for the same market+symbol."""
    # map: (market, symbol) -> {day: first price}
    series: dict[tuple, dict] = {}
    for day, market, symbol, price in first_price_rows:
        series.setdefault((market, symbol), {})[day] = price

    latest: dict[tuple, tuple] = {}
    for row in sentiment_rows:  # ORDER BY id from the DB: later rows overwrite
        latest[(str(row[1])[:10], row[2], row[3])] = row

    out = []
    for row in sorted(latest.values(), key=lambda r: (str(r[1])[:10], str(r[2]), str(r[3]))):
        ts, market, symbol, score, label = row[1], row[2], row[3], row[4], row[5]
        day = str(ts)[:10]
        prices = series.get((market, symbol), {})
        day_price = prices.get(day)
        next_day = _next_day(prices, day)
        if day_price is None or next_day is None:
            continue
        move = (prices[next_day] - day_price) / day_price
        out.append({"day": day, "market": market, "symbol": symbol,
                    "score": float(score), "label": label, "move": move})
    return out


def _next_day(prices: dict, day: str) -> str | None:
    later = sorted(d for d in prices if d > day)
    return later[0] if later else None


def analyse(obs: list[dict]) -> dict:
    days = {o["day"] for o in obs}
    bull_right = bull_wrong = 0
    bear_right = bear_wrong = 0
    for o in obs:
        up = o["move"] > 0
        if o["label"] == "bullish":
            if up:
                bull_right += 1
            else:
                bull_wrong += 1
        elif o["label"] == "bearish":
            if not up:
                bear_right += 1
            else:
                bear_wrong += 1
    return {
        "days": len(days),
        "observations": len(obs),
        "bullish": (bull_right, bull_wrong),
        "bearish": (bear_right, bear_wrong),
    }


def format_report(rep: dict) -> str:
    bull = rep["bullish"]
    bear = rep["bearish"]
    lines = [
        f"Sentiment experiment: {rep['observations']} observations over {rep['days']} day(s).",
        f"  Bullish cases {bull[0]}/{bull[0] + bull[1]}, bearish cases {bear[0]}/{bear[0] + bear[1]}.",
    ]
    if bull[0] + bull[1] < 30 or bear[0] + bear[1] < 30:
        lines.append("  TOO FEW to conclude anything (need at least 30 of each). "
                     "Keep running FRIDAY on trading days.")
    else:
        bull_pct = bull[0] / (bull[0] + bull[1]) * 100
        bear_pct = bear[0] / (bear[0] + bear[1]) * 100 if bear[0] + bear[1] else 0
        lines.append(f"  Bullish accuracy {bull_pct:.0f}%, bearish accuracy {bear_pct:.0f}%.")
        if bull_pct >= 60 and bear_pct >= 60:
            lines.append("  Both directions right most of the time: sentiment has real signal here.")
        else:
            lines.append("  Not consistently right in both directions: treat sentiment as context, not a signal.")
    return "\n".join(lines)
