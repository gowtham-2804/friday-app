"""Signal agent: sentiment + trend rules that turn research into buy/sell intents.

Buy rule: fresh bullish sentiment above the threshold AND price above the long SMA.
Sell rule (for open positions): price below the 20-day average (trend broke).
Also home to the offline backtester used by `backtest`, `sweep` and `lab`.
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from ..config import Config
from ..db import DB, today_utc
from ..engine import Engine
from ..models import Market, OrderIntent, Side
from ..watchlist import WATCHLIST, yf_symbol
from .fundamentals import cached_fundamentals, quality_reasons

TREND_AVG_DAYS = 20


def yf_bars(ticker: str, period: str = "1y") -> pd.DataFrame:
    import yfinance as yf

    hist = yf.Ticker(ticker).history(period=period)
    if hist is None or hist.empty:
        raise ValueError("no bars")
    return hist


def _last_price(db: DB, market: Market, symbol: str) -> float | None:
    prices = db.last_prices(market.value)
    if symbol in prices:
        return prices[symbol]
    rows = db._query(
        "SELECT price FROM prices WHERE market=? AND symbol=? ORDER BY id DESC LIMIT 1",
        (market.value, symbol))
    return float(rows[0]["price"]) if rows else None


def _latest_sentiment(db: DB, market: Market, symbol: str, max_age_days: float = 2.0):
    rows = db._query(
        "SELECT score, ts FROM sentiment WHERE market=? AND symbol=? ORDER BY id DESC LIMIT 1",
        (market.value, symbol))
    if not rows:
        return None
    score, ts = rows[0]["score"], rows[0]["ts"]
    try:
        age_days = (today_utc() - date.fromisoformat(str(ts)[:10])).days
        if age_days > max_age_days:
            return None
    except (ValueError, TypeError):
        return None
    return float(score)


class SignalAgent:
    def __init__(self, cfg: Config, db: DB, engine: Engine):
        self.cfg = cfg
        self.db = db
        self.engine = engine

    @classmethod
    def from_config(cls, cfg: Config, db: DB, engine: Engine) -> "SignalAgent":
        return cls(cfg, db, engine)

    def run(self, market: Market) -> list[dict]:
        decisions: list[dict] = []
        for sym in WATCHLIST.get(market, []):
            try:
                decisions.append(self._decide(market, sym))
            except Exception as e:  # noqa: BLE001
                decisions.append({"symbol": sym, "action": "hold", "executed": False,
                                  "reason": f"error: {type(e).__name__}"})
        return decisions

    def _decide(self, market: Market, sym: str) -> dict:
        price = _last_price(self.db, market, sym)
        if price is None:
            return {"symbol": sym, "action": "hold", "executed": False,
                    "reason": "no price data yet"}
        bars = yf_bars(yf_symbol(market, sym), "1y")
        closes = bars["Close"].dropna()
        sma_long = closes.tail(self.cfg.signal_sma_days).mean() if len(closes) >= 20 else closes.mean()
        sma_short = closes.tail(TREND_AVG_DAYS).mean()
        sentiment = _latest_sentiment(self.db, market, sym)

        positions = self.engine.brokers[market].get_positions()
        pos = positions.get(sym)

        if pos is not None and pos.qty > 0:
            if price < sma_short:
                intent = OrderIntent(market, sym, Side.SELL, pos.qty, price,
                                     reason=f"trend broke ({price:.2f} below {TREND_AVG_DAYS}d avg {sma_short:.2f})")
                d = self.engine.submit(intent)
                return {"symbol": sym, "action": "sell", "executed": d.approved,
                        "reason": d.reason if d.approved else d.reason}
            return {"symbol": sym, "action": "hold", "executed": False,
                    "reason": "holding; trend and sentiment intact"}

        if sentiment is None:
            return {"symbol": sym, "action": "hold", "executed": False,
                    "reason": "no fresh sentiment"}
        if sentiment >= self.cfg.signal_buy_sentiment and price > sma_long:
            if self.cfg.fundamentals_gate:
                info = cached_fundamentals(self.db, yf_symbol(market, sym))
                fails = quality_reasons(info, self.cfg)
                if fails:
                    return {"symbol": sym, "action": "hold", "executed": False,
                            "reason": f"fundamental quality filter: {'; '.join(fails)}"}
            max_pos_value = self.cfg.limits_for(market.value)[0]
            # Aim for the largest qty whose value fits the per-position
            # limit (the engine caps held+new value per symbol at it).
            if price > max_pos_value and market is not Market.CRYPTO:
                # One whole unit alone breaks the limit (e.g. a ₹1.4L stock
                # vs a ₹50k cap): skip gracefully instead of forcing qty=1
                # into a guaranteed engine rejection every scan.
                return {"symbol": sym, "action": "hold", "executed": False,
                        "reason": f"price {price:.2f} above position limit "
                                  f"{max_pos_value:.2f} for a single unit"}
            qty = int(max_pos_value / price)
            if qty < 1:
                # Crypto only (price above the $ limit, e.g. 1 BTC vs a
                # $100 cap): size a fractional coin, floored so the order
                # value never exceeds the limit. Previously qty was forced
                # to 1 and every BTC/ETH/BNB/SOL buy was rejected forever.
                qty = int(max_pos_value / price * 1_000_000) / 1_000_000
                if qty <= 0:
                    return {"symbol": sym, "action": "hold", "executed": False,
                            "reason": f"price {price:.2f} too high for position "
                                      f"limit {max_pos_value:.2f}"}
            stop = round(price * (1 - self.cfg.signal_stop_pct), 2)
            intent = OrderIntent(market, sym, Side.BUY, qty, price, stop,
                                 reason=f"sentiment {sentiment:+.2f} and uptrend ({price:.2f} > {sma_long:.2f})")
            d = self.engine.submit(intent)
            return {"symbol": sym, "action": "buy", "executed": d.approved,
                    "reason": d.reason}
        return {"symbol": sym, "action": "hold", "executed": False,
                "reason": f"sentiment {sentiment:+.2f} below +{self.cfg.signal_buy_sentiment:.2f}"}


# ---------------------------------------------------------------- backtester

def backtest(bars: pd.DataFrame, stop_pct: float, sma_days: int, cost: float) -> dict:
    """Trend rule: hold when close > SMA, cash otherwise, with a hard stop-loss."""
    closes = bars["Close"].dropna()
    if len(closes) < sma_days + 5:
        raise ValueError("not enough bars")
    in_position = False
    entry = 0.0
    trades = 0
    wins = 0
    equity = 1.0
    for i in range(sma_days, len(closes)):
        price = float(closes.iloc[i])
        sma = float(closes.iloc[max(0, i - sma_days + 1):i + 1].mean())
        if in_position:
            if price <= entry * (1 - stop_pct) or price < sma:
                equity *= 1 + (price / entry - 1) - cost
                trades += 1
                wins += 1 if price > entry else 0
                in_position = False
        else:
            if price > sma:
                entry = price
                in_position = True
    if in_position:  # close at the last price at backtest end
        price = float(closes.iloc[-1])
        equity *= 1 + (price / entry - 1) - cost
        trades += 1
        wins += 1 if price > entry else 0
    buy_hold = float(closes.iloc[-1] / closes.iloc[sma_days] - 1)
    return {
        "trades": trades,
        "wins": wins,
        "return_pct": (equity - 1.0) * 100.0,
        "buy_hold_pct": buy_hold * 100.0,
    }


def _split(bars: pd.DataFrame):
    closes = bars["Close"].dropna()
    cut = int(len(closes) * 0.6)
    return closes.iloc[:cut], closes.iloc[cut:]


def sweep(data: dict[str, pd.DataFrame], cost_fn) -> list[dict]:
    """Try (sma, stop) combinations on every series; aggregate TRAIN (first 60%)
    and TEST (last 40%) per combination."""
    rows: list[dict] = []
    stops = [None, 0.02, 0.03, 0.05]
    smas = [20, 50, 100]
    acc: dict[tuple, dict] = {}
    for key, bars in data.items():
        cost = cost_fn(key.split(":")[0])
        train_c, test_c = _split(bars)
        bh_train = float(train_c.iloc[-1] / train_c.iloc[0] - 1) * 100
        bh_test = float(test_c.iloc[-1] / test_c.iloc[0] - 1) * 100
        for sma in smas:
            for stop in stops:
                sp = stop if stop else 0.06  # no stop -> a loose 6% guard
                try:
                    tr = backtest(bars, sp, sma, cost)
                except ValueError:
                    continue
                # recompute train/test splits for the aggregate
                train_ret = _period_return(train_c, sma, sp, cost)
                test_ret = _period_return(test_c, sma, sp, cost)
                k = (sma, stop)
                a = acc.setdefault(k, {"train": 0.0, "train_bh": 0.0, "test": 0.0,
                                       "test_bh": 0.0, "trades": 0.0, "n": 0})
                a["train"] += train_ret
                a["test"] += test_ret
                a["train_bh"] += bh_train
                a["test_bh"] += bh_test
                a["trades"] += tr["trades"]
                a["n"] += 1
    for (sma, stop), a in acc.items():
        n = max(a["n"], 1)
        rows.append({"sma": sma, "stop": stop,
                     "train": a["train"] / n, "train_bh": a["train_bh"] / n,
                     "test": a["test"] / n, "test_bh": a["test_bh"] / n,
                     "trades": a["trades"]})
    return rows


def _period_return(closes: pd.Series, sma: int, stop: float, cost: float) -> float:
    """Return % of the trend rule over a price window (not a full backtest)."""
    if len(closes) < sma + 5:
        return 0.0
    in_position = False
    entry = 0.0
    equity = 1.0
    for i in range(sma, len(closes)):
        price = float(closes.iloc[i])
        sma_v = float(closes.iloc[max(0, i - sma + 1):i + 1].mean())
        if in_position:
            if price <= entry * (1 - stop) or price < sma_v:
                equity *= 1 + (price / entry - 1) - cost
                in_position = False
        elif price > sma_v:
            entry = price
            in_position = True
    if in_position:
        equity *= 1 + (float(closes.iloc[-1]) / entry - 1) - cost
    return (equity - 1.0) * 100.0


def robust(rows: list[dict]) -> list[dict]:
    """Settings that beat buy&hold in BOTH train and test periods."""
    return [r for r in rows
            if r["train"] > r["train_bh"] and r["test"] > r["test_bh"]
            and r["train"] > 0 and r["test"] > 0]
