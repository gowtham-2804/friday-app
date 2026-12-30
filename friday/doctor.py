"""Self-checks: verify the environment, configuration and database before a run."""

from __future__ import annotations

from .config import Config
from .db import DB, today_utc
from .holidays import holidays_for
from .heartbeat import is_alive
from .models import Market


def run_checks(cfg: Config, db: DB, engine=None) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []

    def add(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    add("paper trading", cfg.paper_trading,
        "on" if cfg.paper_trading else "PAPER_TRADING is off (live trading is not implemented)")
    add("database", db is not None, f"{cfg.db_path}")
    for m in [mm.value for mm in Market]:
        max_pos, max_open, max_loss = cfg.limits_for(m)
        add(f"limits {m}", max_pos > 0 and max_open > 0 and max_loss > 0,
            f"max position {max_pos:,.0f}, max open {max_open}, max daily loss {max_loss:,.0f}")
    # Holiday calendars: each stock market should have a sane number of closures.
    for m in (Market.IN, Market.US, Market.UK):
        n = len(holidays_for(m, today_utc().year))
        add(f"holidays {m.value}", 4 <= n <= 16, f"{n} closures this year")
    add("stop-loss max", 0 < cfg.stop_loss_max_pct <= 0.5,
        f"{cfg.stop_loss_max_pct * 100:.0f}%")
    add("USDINR", cfg.usdinr > 0, f"{cfg.usdinr:.2f} (used to convert US/crypto P&L to INR)")
    add("signal rules", cfg.signal_sma_days >= 20 and 0 < cfg.signal_stop_pct <= 0.5,
        f"SMA {cfg.signal_sma_days}d, stop {cfg.signal_stop_pct * 100:.0f}%")
    if cfg.use_alpaca:
        add("alpaca", bool(cfg.alpaca_key and cfg.alpaca_secret),
            "keys present" if cfg.alpaca_key and cfg.alpaca_secret else "missing ALPACA_KEY/ALPACA_SECRET")
    else:
        add("broker", True, "paper simulator (US uses Alpaca paper only when USE_ALPACA=true)")
    if getattr(cfg, "finbert_enabled", False):
        from .agents.finbert_sentiment import available as _finbert_available

        fb_ok = _finbert_available()
        add("finbert", fb_ok,
            f"{cfg.finbert_model}" if fb_ok else "libraries missing (pip install -r requirements-ai.txt)")
    if getattr(cfg, "eodhd_api_key", ""):
        add("eodhd", True, "fallback prices ready (Yahoo gaps only)")
    if getattr(cfg, "finnhub_api_key", ""):
        add("finnhub", True, "US news + analyst fallback configured")
    channels = []
    if cfg.telegram_token and cfg.telegram_chat_id:
        channels.append("telegram")
    if cfg.email_user and cfg.email_password:
        channels.append("email")
    add("alert channels", True,
        ", ".join(channels) if channels else "(none: alerts stay in the database)")
    try:
        trades = db.all_trades()
        orders = db.recent("orders", 1)
        add("database readable", True, f"{len(trades)} trades, {len(orders)} recent order rows")
    except Exception as e:
        add("database readable", False, str(e))
    # Runtime state: core liveness and the safety switches.
    if engine is not None:
        if is_alive(db):
            add("core alive", True, "heartbeat recent")
        else:
            add("core alive", True, "not running (start with: python main.py run)")
        if engine.kill_switch:
            add("kill switch", True, "ON (no new buys until `python main.py unkill`)")
        else:
            add("kill switch", True, "off")
        if engine.halted:
            add("risk halt", True, "active (clear with: python main.py resume)")
        else:
            add("risk halt", True, "clear")
    return checks


def format_checks(checks: list[tuple[str, bool, str]]) -> str:
    lines = ["FRIDAY doctor", "=" * 40]
    for name, ok, detail in checks:
        mark = "OK " if ok else "FAIL"
        lines.append(f"  [{mark}] {name}" + (f" - {detail}" if detail else ""))
    failed = sum(1 for _, ok, _ in checks if not ok)
    lines.append("")
    lines.append("All checks passed." if not failed else f"{failed} check(s) failed.")
    return "\n".join(lines)
