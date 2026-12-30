"""EODHD end-of-day prices: optional fallback when Yahoo has no data.

Set EODHD_API_KEY (free tier works) to enable; without a key the data
agent behaves exactly as before. Equities only (IN/US/UK): EODHD's
crypto tickers use a different convention, so crypto returns None.
"""

from __future__ import annotations

import requests

_BASE = "https://eodhd.com/api/eod/{sym}"
_STRIP_SUFFIXES = (".NS", ".NSE", ".L", ".LSE", ".US", ".BO")


def eodhd_symbol(market: str, symbol: str) -> str | None:
    """FRIDAY (market, symbol) -> EODHD ticker, or None when unsupported."""
    sym = (symbol or "").upper().strip()
    if not sym:
        return None
    for suffix in _STRIP_SUFFIXES:
        if sym.endswith(suffix):
            sym = sym[:-len(suffix)]
            break
    m = (market or "").upper()
    if m == "IN":
        return f"{sym}.NSE"
    if m == "UK":
        return f"{sym}.LSE"
    if m == "US":
        return f"{sym}.US"
    return None


def latest_close(api_key: str, market: str, symbol: str) -> float | None:
    """Most recent EOD close from EODHD, or None on any failure."""
    if not api_key:
        return None
    esym = eodhd_symbol(market, symbol)
    if not esym:
        return None
    try:
        r = requests.get(_BASE.format(sym=esym),
                         params={"api_token": api_key, "fmt": "json", "period": "d"},
                         timeout=20)
        r.raise_for_status()
        rows = r.json()
        if isinstance(rows, list):
            for row in reversed(rows):
                if not isinstance(row, dict):
                    continue
                try:
                    close = float(row.get("close") or 0)
                except (TypeError, ValueError):
                    continue
                if close > 0:
                    return close
    except Exception:
        return None
    return None
