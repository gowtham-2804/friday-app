"""Watchlists: the scan universe for every market.

Two tiers per market:
- WATCHLIST: the traded universe. The signal agent may open positions here;
  backtest / sweep / lab cover these.
- WATCH_EXTRA: watch-only symbols (prices + news + sentiment, never traded).
  This tier carries the mid- and small-cap names so FRIDAY scans the whole
  market, not just the blue chips.

Every symbol is scanned by the data, news and research agents.
"""

from __future__ import annotations

from .models import Market

# Traded universe (12 per market): liquid large + mid caps.
WATCHLIST: dict[Market, list[str]] = {
    Market.IN: ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "HINDUNILVR",
                "SBIN", "BHARTIARTL", "ITC", "KOTAKBANK", "LT", "AXISBANK"],
    Market.US: ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
                "JPM", "XOM", "MCD", "V", "JNJ"],
    Market.CRYPTO: ["BTC-USD", "ETH-USD", "BNB-USD", "SOL-USD", "XRP-USD",
                    "ADA-USD", "DOGE-USD", "AVAX-USD", "LINK-USD", "DOT-USD",
                    "LTC-USD", "ATOM-USD"],
    Market.UK: ["BP", "SHEL", "HSBA", "GSK", "AZN", "UNVR", "RIO", "BARC",
                "BT", "VOD", "MCS", "DGE"],
}

# Watch-only universe (20 per market): mid- and small caps included.
# Prices and news are collected for sentiment data; the engine never trades these.
WATCH_EXTRA: dict[Market, list[str]] = {
    Market.IN: ["SUNPHARMA", "MARUTI", "BAJFINANCE", "ADANIENT", "WIPRO", "TECHM",
                "TATAMOTORS", "TATASTEEL", "POWERGRID", "ULTRACEMCO", "NESTLEIND",
                "NTPC", "ONGC", "COALINDIA", "INDUSINDBK", "BAJAJ-AUTO", "DIVISLAB",
                "DRREDDY", "CIPLA", "EICHERMOT"],
    Market.US: ["NFLX", "AMD", "INTC", "CSCO", "ORCL", "CRM", "ADBE", "UBER",
                "ABNB", "PFE", "MRK", "ABBV", "KO", "PEP", "WMT", "COST", "DIS",
                "NKE", "DDOG", "SNOW"],
    Market.CRYPTO: ["UNI-USD", "ALGO-USD", "ETC-USD", "ICP-USD", "FIL-USD", "APT-USD",
                    "NEAR-USD", "ARB-USD", "OP-USD", "SUI-USD", "INJ-USD", "TIA-USD",
                    "SEI-USD", "PEPE-USD", "WIF-USD", "FLOKI-USD", "SAND-USD",
                    "AXS-USD", "MANA-USD", "THETA-USD"],
    Market.UK: ["BHP", "AAL", "REL", "NXT", "EZJ", "IAG", "SMT", "IFG", "CCH", "RRS",
                "EXPN", "FRES", "GLEN", "TSCO", "CRDA", "AV", "RR", "IHG", "PLUS", "PRU"],
}


def all_watch(watch_extra: bool) -> dict[Market, list[str]]:
    """The full scan list per market: traded symbols, plus watch-only extras when enabled."""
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
    if market == Market.UK:
        return symbol + ".L"
    if market == Market.CRYPTO:
        return symbol  # already like BTC-USD
    return symbol
