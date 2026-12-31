"""Built-in paper simulator.

State lives in the database under state key "paper:<broker_id>" as JSON:
{"positions": {sym: [qty, avg_price]}, "stops": {sym: stop}, "realized": 0.0, "day": "YYYY-MM-DD"}
so stopping and restarting FRIDAY never loses paper positions or their stop-losses.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from ..db import DB, today_utc
from ..models import Market
from .base import Broker, Position


class PaperBroker(Broker):
    def __init__(self, broker_id: str, db: DB | None = None, tz: str = "UTC",
                 market: Market | None = None):
        self.broker_id = broker_id
        self.db = db
        self.tz = tz
        # The market this broker trades. _last_price() is scoped to it so a
        # symbol that exists in two markets can never be valued with the
        # other market's price/currency. None keeps the legacy
        # search-every-market fallback for ad-hoc brokers.
        self.market = market
        self._lock = threading.Lock()
        self.positions: dict[str, Position] = {}
        self.stops: dict[str, float] = {}
        self.realized: float = 0.0
        self.day: str = str(self._today())
        self._orders: int = 0
        if db is not None:
            self._load()

    def _today(self):
        """Today in this broker's own timezone (its realized-P&L day)."""
        if ZoneInfo is not None:
            try:
                return datetime.now(ZoneInfo(self.tz)).date()
            except Exception:  # noqa: BLE001, S110
                pass
        return today_utc()

    # ---------- persistence ----------

    def _state_key(self) -> str:
        return f"paper:{self.broker_id}"

    def _load(self) -> None:
        raw = self.db.get_state(self._state_key())
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        self.positions = {sym: Position(sym, float(q), float(avg))
                          for sym, (q, avg) in data.get("positions", {}).items()}
        self.stops = {sym: float(s) for sym, s in data.get("stops", {}).items() if s is not None}
        self.realized = float(data.get("realized", 0.0))
        self.day = str(data.get("day", self._today()))

    def _save(self) -> None:
        if self.db is None:
            return
        self.db.set_state_json(self._state_key(), {
            "positions": {sym: [p.qty, p.avg_price] for sym, p in self.positions.items()},
            "stops": self.stops,
            "realized": self.realized,
            "day": self.day,
        })

    # ---------- execution ----------

    def buy(self, symbol: str, qty: float, price: float) -> str:
        with self._lock:
            pos = self.positions.get(symbol)
            if pos is None:
                self.positions[symbol] = Position(symbol, qty, price)
            else:
                total = pos.qty * pos.avg_price + qty * price
                pos.avg_price = total / (pos.qty + qty)
                pos.qty += qty
            self._orders += 1
            self._save()
            return f"paper-{self.broker_id}-{self._orders}"

    def sell(self, symbol: str, qty: float, price: float) -> str:
        with self._lock:
            pos = self.positions.get(symbol)
            if pos is None or pos.qty <= 0:
                raise ValueError(f"no position in {symbol} to sell")
            sell_qty = min(qty, pos.qty)
            self.realized += sell_qty * (price - pos.avg_price)
            pos.qty -= sell_qty
            if pos.qty <= 1e-9:
                del self.positions[symbol]
                self.stops.pop(symbol, None)
            self._orders += 1
            self._save()
            return f"paper-{self.broker_id}-{self._orders}"

    def get_positions(self) -> dict[str, Position]:
        # Copy the Position objects: callers must never see their snapshot mutated
        # by a later buy/sell on the same underlying dict entry.
        with self._lock:
            return {sym: Position(sym, p.qty, p.avg_price) for sym, p in self.positions.items()}

    def day_pnl(self) -> float:
        with self._lock:
            total = 0.0
            for sym, pos in self.positions.items():
                last = self._last_price(sym)
                total += pos.qty * (last - pos.avg_price)
            return total

    def _last_price(self, symbol: str) -> float:
        # Prefer the last price we stored for this symbol in THIS broker's
        # own market; fall back to cost basis. Scoping matters when two
        # markets carry the same ticker: an unscoped scan could mark this
        # position with another market's price (and currency).
        if self.db is not None:
            markets = [self.market.value] if self.market is not None \
                else [m.value for m in Market]
            for market in markets:
                rows = self.db._query(
                    "SELECT price FROM prices WHERE market=? AND symbol=? ORDER BY id DESC LIMIT 1",
                    (market, symbol))
                if rows:
                    return float(rows[0]["price"])
        return self.positions[symbol].avg_price

    def set_stop(self, symbol: str, stop_price: float) -> None:
        with self._lock:
            self.stops[symbol] = float(stop_price)
            self._save()

    def remove_stop(self, symbol: str) -> None:
        with self._lock:
            self.stops.pop(symbol, None)
            self._save()

    def clear(self) -> int:
        """Close out every open position and reset the bookkeeping.

        Used by the `reset` command to start a fresh paper portfolio. Trade
        history in the trades/orders tables is left untouched so analytics still
        works. Returns the number of positions cleared.
        """
        with self._lock:
            n = len(self.positions)
            self.positions = {}
            self.stops = {}
            self.realized = 0.0
            self._save()
            return n

    # ---------- inspection ----------

    def mark_day(self) -> None:
        """Roll the realized P&L bookkeeping to a new day (called by the scheduler)."""
        with self._lock:
            today = str(self._today())
            if today != self.day:
                self.day = today
                self._save()
