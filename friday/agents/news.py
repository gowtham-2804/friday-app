"""News headlines: Yahoo via yfinance, with an RSS fallback (defusedxml, never raw XML)."""

from __future__ import annotations

import time

import yfinance as yf

_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region={region}&lang=en-US"
_REGION = {"IN": "IN", "US": "US", "CRYPTO": "US", "UK": "UK"}


def yf_news(symbol: str, count: int = 8, region: str = "US") -> list[dict]:
    """Normalized headline list: {title, publisher, age_min}.

    `region` is the Yahoo region code used by the RSS fallback (IN/US/UK).
    """
    out: list[dict] = []
    try:
        items = yf.Ticker(symbol).get_news(count=count) or []
        for item in items:
            title = (item.get("title") or "").strip()
            if not title:
                continue
            pub = item.get("publisher") or item.get("provider") or "yahoo"
            out.append({"title": title, "publisher": pub, "age_min": _age_min(item)})
    except Exception:
        pass
    if out:
        return out[:count]
    return _rss_fallback(symbol, count, region)


def _age_min(item: dict) -> float | None:
    ts = item.get("providerPublishTime") or item.get("publisherPublishTime")
    if ts:
        try:
            return max(0.0, (time.time() - float(ts)) / 60.0)
        except (TypeError, ValueError):
            return None
    return None


def _rss_fallback(symbol: str, count: int, region: str = "US") -> list[dict]:
    try:
        from defusedxml import ElementTree as ET
        from urllib.request import urlopen

        url = _RSS_URL.format(sym=symbol, region=region)
        with urlopen(url, timeout=20) as r:
            root = ET.fromstring(r.read())
        out = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            if not title:
                continue
            pub = item.findtext("source") or "yahoo"
            out.append({"title": title, "publisher": pub, "age_min": None})
            if len(out) >= count:
                break
        return out
    except Exception:
        return []


def get_headlines(market, symbol: str, n: int = 3) -> list[dict]:
    """Headlines for a market symbol, with Yahoo ticker mapping applied for stocks."""
    from ..models import Market as _M
    from ..watchlist import yf_symbol

    m = _M(market)
    return yf_news(yf_symbol(m, symbol), n, _REGION.get(m.value, "US"))
