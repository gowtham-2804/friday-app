"""Strategy lab: multi-rule, multi-market comparison over long price history."""

from __future__ import annotations

import pandas as pd

from .agents.signal_agent import _period_return


def default_configs() -> list[dict]:
    """The rule variants the lab sweeps."""
    return [
        {"name": "trend 20d, stop 3%", "sma": 20, "stop": 0.03},
        {"name": "trend 50d, stop 3%", "sma": 50, "stop": 0.03},
        {"name": "trend 100d, stop 3%", "sma": 100, "stop": 0.03},
        {"name": "trend 50d, stop 5%", "sma": 50, "stop": 0.05},
        {"name": "trend 20d, no stop", "sma": 20, "stop": 0.06},
        {"name": "trend 100d, stop 5%", "sma": 100, "stop": 0.05},
    ]


def _max_drawdown(closes: pd.Series, equity: pd.Series) -> float:
    dd = equity / equity.cummax() - 1.0
    return float(dd.min() * 100) if len(dd) else 0.0


def _rule_equity(closes: pd.Series, sma: int, stop: float, cost: float) -> tuple[pd.Series, int]:
    """Equity curve of the trend rule over a window (needed for drawdown).

    Returns (equity_series, trade_count) where a trade is one round-trip.
    """
    equity = [1.0]
    in_position = False
    entry = 0.0
    trades = 0
    for i in range(len(closes)):
        price = float(closes.iloc[i])
        if i >= sma:
            sma_v = float(closes.iloc[max(0, i - sma + 1):i + 1].mean())
            if in_position and (price <= entry * (1 - stop) or price < sma_v):
                equity.append(equity[-1] * (1 + (price / entry - 1) - cost))
                in_position = False
                trades += 1
                continue
            if not in_position and price > sma_v:
                entry = price
                in_position = True
        equity.append(equity[-1])
    # Close any open position at the last price (counts as a trade).
    if in_position:
        price = float(closes.iloc[-1])
        equity[-1] = equity[-1] * (1 + (price / entry - 1) - cost)
        trades += 1
    return pd.Series(equity), trades


def lab(data: dict[str, pd.DataFrame], cost_fn) -> list[dict]:
    """Aggregate every rule across every series; TRAIN = first 60%, TEST = last 40%."""
    rows: list[dict] = []
    stocks = len(data)
    for cfg_ in default_configs():
        sma, stop = cfg_["sma"], cfg_["stop"]
        train_rets, test_rets, bh_train, bh_test, dds, bh_dds, trades = [], [], [], [], [], [], []
        for key, bars in data.items():
            cost = cost_fn(key.split(":")[0])
            closes = bars["Close"].dropna()
            if len(closes) < max(sma, 20) + 5:
                continue
            split = int(len(closes) * 0.6)
            train_c, test_c = closes.iloc[:split], closes.iloc[split:]
            if len(train_c) < sma + 5 or len(test_c) < sma + 5:
                continue
            bh_tr = float(train_c.iloc[-1] / train_c.iloc[0] - 1) * 100
            bh_te = float(test_c.iloc[-1] / test_c.iloc[0] - 1) * 100
            train_rets.append(_period_return(train_c, sma, stop, cost))
            test_rets.append(_period_return(test_c, sma, stop, cost))
            bh_train.append(bh_tr)
            bh_test.append(bh_te)
            eq_test, n_trades = _rule_equity(test_c, sma, stop, cost)
            dds.append(_max_drawdown(test_c, eq_test))
            bh_dds.append(float((test_c / test_c.cummax() - 1.0).min() * 100))
            trades.append(n_trades)
        n = max(len(train_rets), 1)
        train = sum(train_rets) / n
        test = sum(test_rets) / n
        tbh = sum(bh_train) / n
        tebh = sum(bh_test) / n
        rows.append({
            "name": cfg_["name"], "sma": sma, "stop": stop,
            "train": train, "train_bh": tbh, "test": test, "test_bh": tebh,
            "dd": sum(dds) / max(len(dds), 1), "bh_dd": sum(bh_dds) / max(len(bh_dds), 1),
            "trades": sum(trades) / max(len(trades), 1), "stocks": stocks,
            "beats": (train > tbh and test > tebh and train > 0 and test > 0),
        })
    return rows


def index_reference(bars: pd.DataFrame) -> dict:
    """Buy&hold of the index over the same TRAIN/TEST split (no costs)."""
    closes = bars["Close"].dropna()
    split = int(len(closes) * 0.6)
    train_c, test_c = closes.iloc[:split], closes.iloc[split:]
    return {
        "train": float(train_c.iloc[-1] / train_c.iloc[0] - 1) * 100,
        "test": float(test_c.iloc[-1] / test_c.iloc[0] - 1) * 100,
    }
