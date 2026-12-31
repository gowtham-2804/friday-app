"""News headlines: Yahoo via yfinance, with an RSS fallback (defusedxml, never raw XML)."""

from __future__ import annotations

import threading
import time
from datetime import UTC

import yfinance as yf

_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region={region}&lang=en-US"
_REGION = {"IN": "IN", "US": "US", "CRYPTO": "US", "UK": "GB"}
_LANG = {"GB": "en-GB"}
_NEWS_LOCK = threading.Lock()


def _get_news(symbol: str, count: int, region: str):
    """get_news with the Yahoo locale set to the symbol's own region.

    yfinance news follows the global locale (default en-US/US). For
    non-US tickers (.L, .NS) the US-locale request commonly returns an
    empty list — UK/IN news therefore stored 0 headlines and research
    had nothing to score. The locale is process-global, so set it under
    a lock around each call (job threads run per market concurrently).
    """
    with _NEWS_LOCK:
        try:
            yf.config.locale.region = region
            yf.config.locale.lang = _LANG.get(region, "en-US")
        except Exception:  # noqa: BLE001, S110
            pass
        return yf.Ticker(symbol).get_news(count=count)


def yf_news(symbol: str, count: int = 8, region: str = "US") -> list[dict]:
    """Normalized headline list: {title, publisher, age_min}.

    `region` is the Yahoo region code used by the RSS fallback (IN/US/UK).
    """
    out: list[dict] = []
    try:
        items = _get_news(symbol, count, region) or []
        for item in items:
            if not isinstance(item, dict):
                continue
            title, pub, age = _normalize(item)
            if not title:
                continue
            out.append({"title": title, "publisher": pub, "age_min": age})
    except Exception:  # noqa: BLE001, S110
        pass
    if out:
        return out[:count]
    return _rss_fallback(symbol, count, region)


def _normalize(item: dict) -> tuple[str, str, float | None]:
    """Pull (title, publisher, age_min) from either get_news shape.

    yfinance >= 0.2.50 returns nested articles: {"id", "content": {title,
    provider, pubDate}}; older versions returned flat dicts with title /
    publisher / providerPublishTime. Reading only the flat keys yields no
    headlines at all on current yfinance — which silently starved the
    research -> sentiment -> signals pipeline (no positions ever opened).
    """
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    title = (content.get("title") or item.get("title") or "").strip()
    pub = (content.get("publisher") or content.get("provider")
           or item.get("publisher") or item.get("provider") or "yahoo")
    if isinstance(pub, dict):
        pub = pub.get("displayName") or pub.get("name") or "yahoo"
    age = _age_min(content)
    if age is None:
        age = _age_min(item)
    return title, str(pub), age


def _age_min(item: dict) -> float | None:
    ts = item.get("providerPublishTime") or item.get("publisherPublishTime")
    if ts:
        try:
            return max(0.0, (time.time() - float(ts)) / 60.0)
        except (TypeError, ValueError):
            pass
    raw = item.get("pubDate") or item.get("displayTime")
    if raw:
        try:
            from datetime import datetime

            raw_s = str(raw)
            dt = datetime.fromisoformat(raw_s[:-1] + "+00:00" if raw_s.endswith("Z") else raw_s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return max(0.0, (datetime.now(UTC) - dt).total_seconds() / 60.0)
        except (TypeError, ValueError):
            return None
    return None


def _rss_fallback(symbol: str, count: int, region: str = "US") -> list[dict]:
    try:
        from urllib.request import urlopen

        from defusedxml import ElementTree as ET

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
    except Exception:  # noqa: BLE001
        return []


def get_headlines(market, symbol: str, n: int = 3) -> list[dict]:
    """Headlines for a market symbol, with Yahoo ticker mapping applied for stocks."""
    from ..models import Market as _M
    from ..watchlist import yf_symbol

    m = _M(market)
    return yf_news(yf_symbol(m, symbol), n, _REGION.get(m.value, "US"))
