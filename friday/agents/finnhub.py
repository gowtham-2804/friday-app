"""Finnhub free-tier US news + analyst recommendation trends (optional).

Needs FINNHUB_API_KEY (free at finnhub.io). Without a key every helper
is a no-op. US equities only: Finnhub's free tier does not cover
IN/UK/crypto, and those markets keep their Yahoo-only paths.
"""

from __future__ import annotations

import time
from datetime import date, timedelta

import requests

_BASE = "https://finnhub.io/api/v1"


def us_symbol(symbol: str) -> str | None:
    """Plain US ticker for Finnhub, or None for non-US/crypto symbols.

    Only a bare ticker (``AAPL``) or an explicit ``.US`` suffix counts as
    US: stripping ``.NS``/``.L`` would query Finnhub for the wrong listing.
    """
    sym = (symbol or "").upper().strip()
    if not sym or "-" in sym:  # crypto pair like BTC-USD, or empty
        return None
    if sym.endswith(".US"):
        sym = sym[:-len(".US")]
    if "." in sym:  # .NS/.L/.NSE/.LSE/.BO or any other exchange suffix
        return None
    return sym or None


def company_news(api_key: str, symbol: str, days: int = 7) -> list[dict]:
    """Recent company headlines normalized to {title, publisher, age_min}."""
    sym = us_symbol(symbol)
    if not api_key or not sym:
        return []
    to = date.today()
    frm = to - timedelta(days=days)
    try:
        r = requests.get(f"{_BASE}/company-news",
                         params={"symbol": sym, "from": frm.isoformat(),
                                 "to": to.isoformat(), "token": api_key},
                         timeout=20)
        r.raise_for_status()
        rows = r.json()
    except Exception:
        return []
    out: list[dict] = []
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            title = str(item.get("headline") or "").strip()
            if not title:
                continue
            age = None
            try:
                ts = float(item.get("datetime") or 0)
                if ts > 0:
                    age = max(0.0, (time.time() - ts) / 60.0)
            except (TypeError, ValueError):
                pass
            out.append({"title": title,
                        "publisher": str(item.get("source") or "finnhub"),
                        "age_min": age})
    return out


def recommendation(api_key: str, symbol: str) -> dict | None:
    """Latest analyst consensus as {recommendation (1..5 mean), n_analysts}.

    Same shape fundamentals.normalize_info produces from Yahoo, so the
    analyst blend/score code works unchanged. None when unavailable.
    """
    sym = us_symbol(symbol)
    if not api_key or not sym:
        return None
    try:
        r = requests.get(f"{_BASE}/stock/recommendation",
                         params={"symbol": sym, "token": api_key},
                         timeout=20)
        r.raise_for_status()
        rows = r.json()
    except Exception:
        return None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    latest = rows[0]

    def count(key):
        try:
            return int(float(latest.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    strong_buy, buy = count("strongBuy"), count("buy")
    hold, sell, strong_sell = count("hold"), count("sell"), count("strongSell")
    total = strong_buy + buy + hold + sell + strong_sell
    if total <= 0:
        return None
    mean = (strong_buy + 2 * buy + 3 * hold + 4 * sell + 5 * strong_sell) / total
    return {"recommendation": round(mean, 2), "n_analysts": total}


def merge_news(api_key: str, symbol: str, headlines, count: int = 8) -> list[dict]:
    """Yahoo headlines first, Finnhub extras appended (deduped by title)."""
    base = [h for h in (headlines or []) if isinstance(h, dict) and h.get("title")]
    if not api_key:
        return base[:count]
    seen = {str(h["title"]).strip().lower() for h in base}
    for extra in company_news(api_key, symbol):
        key = str(extra["title"]).strip().lower()
        if key and key not in seen:
            base.append(extra)
            seen.add(key)
    return base[:count]
