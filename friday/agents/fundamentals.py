"""Fundamentals + analyst ratings (Yahoo via yfinance), cached in DB state.

Two consumers:
- Research blends the analyst recommendation mean into its headline
  sentiment score (Zacks/TipRanks-style analyst signal, free from Yahoo).
- The signal agent applies a fundamental quality gate (trailing PE, ROE,
  leverage) before buying (FinViz/YCharts-style screener filter).

`info` calls are cached 24h in DB state under `fundamentals:{ticker}`
(research refreshes them on its regular passes) so the fast scan cadence
stays cheap. Every helper is total: missing Yahoo fields degrade to None
(no data), never an exception — absent data alone never blocks a trade.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import finnhub

CACHE_HOURS = 24


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalize_info(raw: dict) -> dict:
    """Yahoo `info` dict -> normalized {pe, roe, debt_to_equity, ...}.
    Yahoo reports debtToEquity as a percentage (152.0 == 1.52), hence /100.
    """
    raw = raw or {}
    de = _f(raw.get("debtToEquity"))
    return {
        "pe": _f(raw.get("trailingPE")),
        "roe": _f(raw.get("returnOnEquity")),
        "debt_to_equity": (de / 100.0) if de is not None else None,
        "dividend_yield": _f(raw.get("dividendYield")),
        "recommendation": _f(raw.get("recommendationMean")),
        "n_analysts": int(_f(raw.get("numberOfAnalystOpinions")) or 0),
        "target_mean": _f(raw.get("targetMeanPrice")),
    }


def analyst_score(info: dict, min_opinions: int = 3) -> float | None:
    """Map Yahoo recommendationMean (1=strong buy .. 5=sell) to [-1, +1].
    1.0 -> +1, 2.0 -> +0.5, 3.0 -> 0, 5.0 -> -1. None when Yahoo has no
    usable consensus (missing mean, or too few analysts to trust it).
    """
    if not info:
        return None
    rec = info.get("recommendation")
    if rec is None or (info.get("n_analysts") or 0) < min_opinions:
        return None
    return max(-1.0, min(1.0, (3.0 - rec) / 2.0))


def quality_reasons(info: dict, cfg) -> list[str]:
    """Fundamental quality failures for the buy gate ([] = pass).

    Only fields Yahoo actually reported can fail: a missing PE/ROE/leverage
    never blocks a trade by itself.
    """
    if not info:
        return []
    out = []
    pe = info.get("pe")
    if pe is not None and pe > cfg.fund_max_pe:
        out.append(f"PE {pe:.1f} > {cfg.fund_max_pe:g}")
    roe = info.get("roe")
    if roe is not None and roe < cfg.fund_min_roe:
        out.append(f"ROE {roe * 100:.1f}% < {cfg.fund_min_roe * 100:g}%")
    de = info.get("debt_to_equity")
    if de is not None and de > cfg.fund_max_debt_equity:
        out.append(f"D/E {de:.2f} > {cfg.fund_max_debt_equity:g}")
    return out


def summary(info: dict) -> str:
    """Compact one-line fundamentals fragment for sentiment reasons."""
    if not info:
        return ""
    parts = []
    if info.get("pe") is not None:
        parts.append(f"PE {info['pe']:.1f}")
    if info.get("roe") is not None:
        parts.append(f"ROE {info['roe'] * 100:.0f}%")
    if info.get("debt_to_equity") is not None:
        parts.append(f"D/E {info['debt_to_equity']:.2f}")
    return " ".join(parts)


def fetch_info(ticker: str) -> dict:
    """Live Yahoo fundamentals for one ticker; {} on any failure."""
    try:
        import yfinance as yf

        return normalize_info(yf.Ticker(ticker).info or {})
    except Exception:
        return {}


def _cache_key(ticker: str) -> str:
    return f"fundamentals:{ticker}"


def _fresh(ts, max_age_h: float) -> bool:
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() <= max_age_h * 3600


def get_fundamentals(db, ticker: str, max_age_h: float = CACHE_HOURS, cfg=None) -> dict:
    """Cached fundamentals for a ticker, fetching when stale/missing.

    On fetch failure the stale snapshot (if any) is served instead of
    nothing, so a transient Yahoo outage does not blank the cache.
    When cfg has a Finnhub key and Yahoo reported no analyst consensus,
    the Finnhub recommendation trend fills it in (US tickers only);
    enrichment happens on refresh, so existing cached snapshots pick it
    up at their next daily refresh.
    """
    cached = db.get_state_json(_cache_key(ticker)) if db is not None else None
    if cached and _fresh(cached.get("ts"), max_age_h):
        return cached.get("info") or {}
    info = fetch_info(ticker)
    finnhub_key = getattr(cfg, "finnhub_api_key", "") if cfg is not None else ""
    if finnhub_key and info.get("recommendation") is None:
        try:
            rec = finnhub.recommendation(finnhub_key, ticker)
        except Exception:
            rec = None
        if rec:
            info = {**info, **rec}
    if info:
        if db is not None:
            db.set_state_json(_cache_key(ticker), {
                "info": info,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
        return info
    return (cached or {}).get("info") or {}


def cached_fundamentals(db, ticker: str) -> dict:
    """Cache-only read for the signal buy gate (no network on scan path).
    Returns the last snapshot research stored (possibly stale), or {}."""
    cached = db.get_state_json(_cache_key(ticker)) if db is not None else None
    return (cached or {}).get("info") or {}
