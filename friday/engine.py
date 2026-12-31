"""The trading engine: intent -> risk rules -> broker -> database -> alert.

Risk rules are hard-coded (no AI): mandatory stop-loss, position size, max open
trades, per-market and global daily loss limits, kill switch and risk halt.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .db import DB, today_utc
from .models import Market, OrderIntent, Side
from .notify import Notifier


@dataclass
class Decision:
    approved: bool
    reason: str
    order_id: int | None = None
    filled_price: float | None = None


class Engine:
    def __init__(self, cfg: Config, db: DB, brokers: dict[Market, object], notifier: Notifier):
        self.cfg = cfg
        self.db = db
        self.brokers = brokers
        self.notifier = notifier
        self.kill_switch = db.get_state("kill_switch", "0") == "1"
        self.halted = db.get_state("halted", "0") == "1"

    # ---------- kill switch / halt ----------

    def set_kill(self, on: bool) -> None:
        self.kill_switch = bool(on)
        self.db.set_state("kill_switch", "1" if on else "0")
        level = "critical" if on else "warn"
        self.notifier.send(level, f"FRIDAY kill switch turned {'ON' if on else 'OFF'}.")

    def resume(self) -> None:
        self.halted = False
        self.db.set_state("halted", "0")
        self.notifier.send("warn", "FRIDAY risk halt cleared (resume).")

    def _halt(self, msg: str) -> None:
        self.halted = True
        self.db.set_state("halted", "1")
        self.notifier.send("critical", msg)

    # ---------- P&L guards ----------

    def _realized_today(self, market: Market) -> float:
        total = 0.0
        for t in self.db.trades_on(str(today_utc())):
            if t[2] == market.value:
                total += float(t[7])
        return total

    def _day_pnl(self, market: Market) -> float:
        broker = self.brokers.get(market)
        if broker is None:
            return 0.0
        try:
            unrealized = broker.day_pnl()
        except Exception:  # noqa: BLE001
            unrealized = 0.0
        return self._realized_today(market) + unrealized

    def _global_day_pnl_inr(self) -> float:
        """Sum of every market's day P&L, converted to INR for the global guard."""
        total = 0.0
        for m in Market:
            pnl = self._day_pnl(m)
            if m == Market.IN:
                total += pnl
            elif m == Market.UK:
                total += self.cfg.to_inr(pnl, "GBP")
            else:
                total += self.cfg.to_inr(pnl)
        return total

    # ---------- submission ----------

    def submit(self, intent: OrderIntent) -> Decision:
        market = intent.market
        broker = self.brokers.get(market)
        if broker is None:
            return self._reject(intent, f"no broker for market {market.value}")

        if intent.side == Side.BUY:
            if self.kill_switch:
                return self._reject(intent, "kill switch is ON")
            if self.halted:
                return self._reject(intent, "risk halt is active (use resume)")
            return self._handle_buy(intent, broker)
        return self._handle_sell(intent, broker)

    def _reject(self, intent: OrderIntent, reason: str) -> Decision:
        self.db.record_order(intent.market.value, intent.symbol, intent.side.value,
                             intent.qty, intent.price, intent.stop_loss,
                             "rejected", reason, source=intent.source)
        return Decision(False, reason)

    def _handle_buy(self, intent: OrderIntent, broker) -> Decision:
        cfg = self.cfg

        if intent.price <= 0:
            return self._reject(intent, "price must be positive")
        if intent.qty <= 0:
            return self._reject(intent, "qty must be positive")

        if intent.stop_loss is None or intent.stop_loss <= 0:
            return self._reject(intent, "stop-loss is mandatory")
        if intent.stop_loss >= intent.price:
            return self._reject(intent, "stop-loss must be below the buy price")

        max_stop_pct = cfg.stop_loss_max_pct
        if (intent.price - intent.stop_loss) / intent.price > max_stop_pct:
            return self._reject(
                intent,
                f"stop-loss wider than max {max_stop_pct * 100:.0f}% "
                f"({(intent.price - intent.stop_loss) / intent.price * 100:.1f}%)")

        max_pos_value, max_open, max_daily_loss = cfg.limits_for(intent.market.value)

        new_value = intent.value
        positions = broker.get_positions()
        # The cap is PER POSITION: deployable capital is cap x max_open
        # (see the scoreboard), so only this symbol's held value + the new
        # order counts against it — not the whole portfolio. The old
        # cumulative check capped total exposure at one position's cap,
        # so a second full-size position in a market could never open.
        existing = positions.get(intent.symbol)
        held_in_symbol = existing.cost() if existing is not None else 0.0
        if held_in_symbol + new_value > max_pos_value:
            return self._reject(
                intent,
                f"position size above limit ({held_in_symbol + new_value:,.2f} > {max_pos_value:,.2f})")

        if len(positions) >= max_open:
            return self._reject(intent, f"max open trades reached ({len(positions)} >= {max_open})")

        day_pnl = self._day_pnl(intent.market)
        if day_pnl <= -max_daily_loss:
            self._halt(
                f"FRIDAY risk halt: {intent.market.value} day loss {day_pnl:,.2f} hit the "
                f"{max_daily_loss:,.2f} limit. No new buys until you run: python main.py resume")
            return self._reject(intent, f"daily loss limit reached ({day_pnl:,.2f})")

        if self._global_day_pnl_inr() <= -cfg.global_daily_loss_inr:
            self._halt(
                f"FRIDAY risk halt: global day loss crossed the "
                f"{cfg.global_daily_loss_inr:,.0f} INR limit. No new buys until you run: python main.py resume")
            return self._reject(intent, "global daily loss limit reached")

        try:
            oid = broker.buy(intent.symbol, intent.qty, intent.price)
        except Exception as e:  # noqa: BLE001
            return self._reject(intent, f"broker buy failed: {type(e).__name__}: {e}")
        try:
            broker.set_stop(intent.symbol, intent.stop_loss)
        except Exception as e:  # noqa: BLE001 # filled but unprotected: keep the fill, shout loudly
            self.db.log("warn", f"stop-loss for {intent.symbol} could not be set after buy: {e}")
        oid_local = self.db.record_order(intent.market.value, intent.symbol, intent.side.value,
                                         intent.qty, intent.price, intent.stop_loss,
                                         "filled", intent.reason, oid, intent.source)
        self.notifier.send("info", f"BUY filled: {intent.market.value} {intent.symbol} "
                                   f"{intent.qty} x {intent.price:.2f} (stop {intent.stop_loss:.2f})",
                           important=True)
        return Decision(True, intent.reason, order_id=oid_local, filled_price=intent.price)

    def _handle_sell(self, intent: OrderIntent, broker) -> Decision:
        if intent.qty <= 0:
            return self._reject(intent, "qty must be positive")
        if intent.price <= 0:
            return self._reject(intent, "price must be positive")
        positions = broker.get_positions()
        pos = positions.get(intent.symbol)
        if pos is None or pos.qty <= 0:
            return self._reject(intent, "no position to sell")
        if intent.qty > pos.qty:
            return self._reject(intent, f"qty above position ({intent.qty} > {pos.qty:g})")

        try:
            oid = broker.sell(intent.symbol, intent.qty, intent.price)
        except Exception as e:  # noqa: BLE001
            return self._reject(intent, f"broker sell failed: {type(e).__name__}: {e}")
        pnl = intent.qty * (intent.price - pos.avg_price)
        self.db.record_trade(intent.market.value, intent.symbol, intent.qty,
                             pos.avg_price, intent.price, pnl, intent.reason)
        oid_local = self.db.record_order(intent.market.value, intent.symbol, intent.side.value,
                                         intent.qty, intent.price, None,
                                         "filled", intent.reason, oid, intent.source)
        self.notifier.send("info", f"SELL filled: {intent.market.value} {intent.symbol} "
                                   f"{intent.qty} x {intent.price:.2f} (P&L {pnl:+.2f})",
                           important=True)
        return Decision(True, intent.reason, order_id=oid_local, filled_price=intent.price)

    # ---------- stop-loss monitoring ----------

    def check_stops(self, market: Market, prices: dict[str, float]) -> int:
        """Sell out any position whose stop was hit. Returns the number of stops hit."""
        broker = self.brokers.get(market)
        if broker is None:
            return 0
        hits = 0
        for sym, stop in list(getattr(broker, "stops", {}).items()):
            price = prices.get(sym)
            if price is None or stop is None:
                continue
            if price <= stop:
                pos = broker.get_positions().get(sym)
                if pos is None or pos.qty <= 0:
                    broker.remove_stop(sym)
                    continue
                qty, avg = pos.qty, pos.avg_price  # snapshot before the sell mutates anything
                try:
                    broker.sell(sym, qty, price)
                except Exception as e:  # noqa: BLE001
                    self.db.log("warn", f"stop-loss sell failed for {sym}: {e}")
                    continue
                pnl = qty * (price - avg)
                self.db.record_trade(market.value, sym, qty, avg, price,
                                     pnl, "stop-loss hit")
                self.db.record_order(market.value, sym, Side.SELL.value, qty, price, None,
                                     "filled", "stop-loss hit", source="stop")
                self.notifier.send("warn", f"STOP-OUT: {market.value} {sym} sold at {price:.2f} "
                                           f"(stop {stop:.2f}, P&L {pnl:+.2f})")
                hits += 1
        return hits

    def open_position_count(self, market: Market) -> int:
        broker = self.brokers.get(market)
        if broker is None:
            return 0
        return len(broker.get_positions())

    def clear_positions(self, market: Market) -> tuple[bool, str]:
        """Clear every open position for a market (paper reset).

        Returns (ok, message). Trade history is preserved; only the live paper
        bookkeeping is wiped.
        """
        broker = self.brokers.get(market)
        if broker is None:
            return False, f"no broker for market {market.value}"
        clear = getattr(broker, "clear", None)
        if clear is None:
            return False, (f"{market.value} broker does not support reset "
                           f"(clear positions manually in the broker dashboard)")
        try:
            n = clear()
        except Exception as e:  # noqa: BLE001
            return False, f"reset failed for {market.value}: {type(e).__name__}: {e}"
        self.notifier.send("warn", f"FRIDAY paper positions cleared for {market.value} "
                                   f"({n} position(s) closed out). Trade history kept.")
        return True, f"{market.value}: cleared {n} position(s)"
