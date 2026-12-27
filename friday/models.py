"""Core data models shared by the whole FRIDAY core."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Optional


class Market(enum.Enum):
    """Trading venues. CRYPTO trades 24/7."""

    IN = "IN"
    US = "US"
    CRYPTO = "CRYPTO"
    UK = "UK"

    def __str__(self) -> str:  # prints as the plain code, e.g. "IN"
        return self.value


class Side(enum.Enum):
    BUY = "buy"
    SELL = "sell"

    def __str__(self) -> str:
        return self.value


@dataclass
class OrderIntent:
    """A request to trade. The engine runs it through the risk rules before any broker sees it."""

    market: Market
    symbol: str
    side: Side
    qty: float
    price: float
    stop_loss: Optional[float] = None
    reason: str = ""
    source: str = "manual"

    @property
    def value(self) -> float:
        return self.qty * self.price
