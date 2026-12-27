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
                 log_every_s: float = 300.0, engine=None):
        self.db = db
        self.brokers = brokers
        self.notifier = notifier
        self.watchlist = watchlist
        self.log_every_s = log_every_s
        self.engine = engine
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

    def run(self, market: Market) -> dict[str, float]:
        got: dict[str, float] = {}
        for sym in self.watchlist.get(market, []):
            price = self._price_for(market, sym)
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
