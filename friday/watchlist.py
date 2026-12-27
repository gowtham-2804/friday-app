"""Watchlists: the 5 traded symbols per market plus the extra 5 that are watched
(prices + news only, never traded) to collect sentiment data faster."""

from __future__ import annotations

from .models import Market

# Traded universe. Crypto symbols are already Yahoo-format tickers (BTC-USD).
WATCHLIST: dict[Market, list[str]] = {
    Market.IN: ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"],
    Market.US: ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN"],
    Market.CRYPTO: ["BTC-USD", "ETH-USD", "BNB-USD", "SOL-USD", "XRP-USD"],
}

# Watch-only universe (sentiment data collection; the engine never trades these).
WATCH_EXTRA: dict[Market, list[str]] = {
    Market.IN: ["SUNPHARMA", "MARUTI", "BAJFINANCE", "HINDUNILVR", "AXISBANK"],
    Market.US: ["META", "TSLA", "JPM", "XOM", "MCD"],
    Market.CRYPTO: ["ADA-USD", "DOGE-USD", "AVAX-USD", "LINK-USD", "DOT-USD"],
}


def all_watch(watch_extra: bool) -> dict[Market, list[str]]:
    """The full list per market: traded symbols, plus watch-only extras when enabled."""
    out = {}
    for m in Market:
        symbols = list(WATCHLIST[m])
        if watch_extra:
            symbols += list(WATCH_EXTRA[m])
        out[m] = symbols
    return out


def yf_symbol(market: Market, symbol: str) -> str:
    """Map an internal symbol to the Yahoo Finance ticker."""
    if market == Market.IN:
        return symbol + ".NS"
    if market == Market.CRYPTO:
        return symbol  # already like BTC-USD
    return symbol
