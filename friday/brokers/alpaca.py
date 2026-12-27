"""Alpaca PAPER trading adapter (US stocks only).

Talks to the Alpaca paper-trading REST API. Crypto and India still run on the
built-in PaperBroker: there is no Alpaca paper market for them in this build.
"""

from __future__ import annotations

import threading

import requests

from .base import Broker, Position

_BASE = "https://paper-api.alpaca.com/v2"


class AlpacaPaperBroker(Broker):
    broker_id = "alpaca-paper"

    def __init__(self, key: str, secret: str):
        self.key = key
        self.secret = secret
        self._lock = threading.Lock()
        self._positions: dict[str, Position] = {}
        self._stops: dict[str, float] = {}
        self._refresh_positions()

    def _headers(self) -> dict:
        return {"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret}

    def _refresh_positions(self) -> None:
        try:
            r = requests.get(f"{_BASE}/positions", headers=self._headers(), timeout=30)
            r.raise_for_status()
            positions = {}
            for p in r.json():
                sym = p.get("symbol", "")
                qty = float(p.get("qty", 0) or 0)
                avg = float(p.get("avg_entry_price", 0) or 0)
                if qty > 0:
                    positions[sym] = Position(sym, qty, avg)
            with self._lock:
                self._positions = positions
        except Exception:
            # Keep whatever we last knew; paper mode must survive a flaky API.
            pass

    def _submit(self, side: str, symbol: str, qty: float, price: float | None) -> str:
        payload = {"symbol": symbol, "qty": str(int(qty)), "side": side, "type": "market"}
        if price:
            payload = {"symbol": symbol, "qty": str(int(qty)), "side": side,
                       "type": "limit", "limit_price": str(price)}
        r = requests.post(f"{_BASE}/orders", json=payload, headers=self._headers(), timeout=30)
        r.raise_for_status()
        oid = r.json().get("id", "")
        self._refresh_positions()
        return oid

    def buy(self, symbol: str, qty: float, price: float) -> str:
        return self._submit("buy", symbol, qty, price)

    def sell(self, symbol: str, qty: float, price: float) -> str:
        return self._submit("sell", symbol, qty, price)

    def get_positions(self) -> dict[str, Position]:
        self._refresh_positions()
        with self._lock:
            return {sym: Position(sym, p.qty, p.avg_price)
                    for sym, p in self._positions.items()}

    def day_pnl(self) -> float:
        try:
            r = requests.get(f"{_BASE}/account", headers=self._headers(), timeout=30)
            r.raise_for_status()
            return float(r.json().get("equity", 0) or 0)
        except Exception:
            return 0.0

    def set_stop(self, symbol: str, stop_price: float) -> None:
        with self._lock:
            self._stops[symbol] = float(stop_price)

    def remove_stop(self, symbol: str) -> None:
        with self._lock:
            self._stops.pop(symbol, None)
