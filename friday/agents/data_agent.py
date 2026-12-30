"""Data agent: pulls latest prices for a market, stores them, and runs stop-loss checks."""

from __future__ import annotations

import time

import yfinance as yf

from ..db import DB
from ..models import Market
from ..notify import Notifier
from .news import yf_news


class DataAgent:
    def __init__(self, db: DB, brokers, notifier: Notifier, watchlist: dict[Market, list[str]],
                 log_every_s: float = 300.0, engine=None, fallback_fn=None):
        self.db = db
        self.brokers = brokers
        self.notifier = notifier
        self.watchlist = watchlist
        self.log_every_s = log_every_s
        self.engine = engine
        # Optional (market, symbol) -> price fallback (e.g. EODHD) used only
        # when Yahoo has no data for a symbol. None = Yahoo only, as before.
        self.fallback_fn = fallback_fn
        self._last_log = 0.0

    def _price_for(self, market: Market, symbol: str) -> float | None:
        try:
            ticker = yf.Ticker(_yf_ticker(market, symbol))
            hist = ticker.history(period="5d")
            if hist is None or hist.empty:
                return None
            row = hist.iloc[-1]
            price = float(row["Close"])
            if price <= 0:
                return None
            return price
        except Exception:
            return None

    def _download_prices(self, tickers: list[str]) -> dict[str, float]:
        """One batched Yahoo download for the whole market.

        At the 60s scan cadence, 32 per-symbol history calls per market
        were unsustainable (throttling/block risk); a single download
        with threads fetches the same closes in one request set. Any
        ticker missing from the batch falls back to _price_for in run().
        """
        if not tickers:
            return {}
        try:
            data = yf.download(tickers, period="5d", group_by="ticker",
                               threads=True, progress=False)
        except Exception:
            return {}
        if data is None or len(data) == 0:
            return {}
        out: dict[str, float] = {}
        multi = getattr(data.columns, "nlevels", 1) > 1
        for t in tickers:
            try:
                if multi and t in data.columns.get_level_values(0):
                    close = data[t]["Close"]
                else:
                    close = data["Close"]
                vals = close.dropna()
                if len(vals):
                    price = float(vals.iloc[-1])
                    if price > 0:
                        out[t] = price
            except Exception:
                continue
        return out

    def run(self, market: Market) -> dict[str, float]:
        symbols = self.watchlist.get(market, [])
        tickers = {sym: _yf_ticker(market, sym) for sym in symbols}
        batch = self._download_prices(list(tickers.values()))
        got: dict[str, float] = {}
        for sym in symbols:
            price = batch.get(tickers[sym])
            if price is None:
                price = self._price_for(market, sym)
            if price is None and self.fallback_fn is not None:
                try:
                    price = self.fallback_fn(market, sym)
                except Exception:
                    price = None
            if price is None:
                if time.time() - self._last_log >= self.log_every_s:
                    self.notifier.send("info", f"{market.value} no price for: {sym}")
                    self._last_log = time.time()
                continue
            got[sym] = price
        if got:
            self.db.record_prices(market.value, got)
        if self.engine is not None:
            self.engine.check_stops(market, got)
        return got


def _yf_ticker(market: Market, symbol: str) -> str:
    from ..watchlist import yf_symbol

    return yf_symbol(market, symbol)


__all__ = ["DataAgent", "yf_news"]
