"""Broker interface shared by the simulator and the Alpaca paper adapter."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Position:
    symbol: str
    qty: float
    avg_price: float

    def cost(self) -> float:
        return self.qty * self.avg_price


class Broker:
    """Common interface. The engine only ever talks to these methods."""

    broker_id: str = "broker"

    def buy(self, symbol: str, qty: float, price: float) -> str:
        """Execute a buy; returns the broker-side order id."""
        raise NotImplementedError

    def sell(self, symbol: str, qty: float, price: float) -> str:
        """Execute a sell; returns the broker-side order id."""
        raise NotImplementedError

    def get_positions(self) -> dict[str, Position]:
        raise NotImplementedError

    def day_pnl(self) -> float:
        """Unrealised P&L of open positions against the last known price."""
        raise NotImplementedError

    def set_stop(self, symbol: str, stop_price: float) -> None:
        raise NotImplementedError

    def remove_stop(self, symbol: str) -> None:
        raise NotImplementedError
