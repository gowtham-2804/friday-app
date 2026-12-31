"""Self-checks: verify the environment, configuration and database before a run."""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime

from .config import Config
from .db import DB, today_utc
from .heartbeat import is_alive, last_beat
from .holidays import holidays_for
from .models import Market
from .scheduler import is_open

# A market that is open but whose newest stored price is older than this is
# flagged stale. The data agent runs every 60s while open, so 5 minutes
# allows several missed scans before doctor cries wolf.
PRICE_FRESH_WITHIN_S = 300.0

_YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL?interval=1d&range=1d"


def _yahoo_reachable_once(timeout_s: float) -> tuple[bool, str]:
    """One Yahoo reachability attempt (no retry). Returns (reachable, detail)."""
    req = urllib.request.Request(_YAHOO_CHART_URL, headers={"User-Agent": "FRIDAY-doctor"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = resp.status
            resp.read(64)
    except urllib.error.HTTPError as e:
        # The server answered but rejected the request (e.g. 401/403/429):
        # the network path works, yet Yahoo will not serve prices either.
        return False, f"HTTP {e.code} from Yahoo"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return False, f"unreachable: {e}"
    if status == 200:
        return True, "HTTP 200 from query1.finance.yahoo.com"
    return False, f"HTTP {status} from Yahoo"


def _probe_yahoo(timeout_s: float = 4.0) -> tuple[bool, str]:
    """Timeout-guarded Yahoo probe: doctor must never hang on the network.

    The attempt runs in a daemon thread joined with a timeout; if it has
    not answered in time the probe reports a timeout instead of blocking.
    """
    box: dict[str, tuple[bool, str]] = {}

    def target() -> None:
        try:
            box["result"] = _yahoo_reachable_once(timeout_s)
        except Exception as e:  # noqa: BLE001 -- doctor reports failures, never crashes on one
            box["result"] = (False, f"{type(e).__name__}: {e}")

    t = threading.Thread(target=target, daemon=True, name="friday-doctor-yahoo")
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        return False, f"timed out after {timeout_s:g}s"
    return box.get("result", (False, "no probe result"))


def _latest_price_ts(db: DB, market: Market) -> str:
    """ISO timestamp of the newest stored price for a market ("" if none)."""
    rows = db._query("SELECT MAX(ts) AS ts FROM prices WHERE market=?", (market.value,))
    return str(rows[0]["ts"]) if rows and rows[0]["ts"] else ""


def _age_s(ts: str, now: datetime) -> float | None:
    """Seconds between a stored ISO timestamp and now (None if unparseable)."""
    try:
        dt = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (now - dt).total_seconds()


def _fmt_age(age_s: float) -> str:
    if age_s < 60:
        return f"{age_s:.0f}s old"
    if age_s < 3600:
        return f"{age_s / 60:.1f}m old"
    return f"{age_s / 3600:.1f}h old"


def run_checks(cfg: Config, db: DB, engine=None, *, check_yahoo: bool = True,
               yahoo_timeout_s: float = 4.0) -> list[tuple[str, bool, str]]:
    """Run every self-check and return (name, ok, detail) rows.

    check_yahoo=False skips the network probe (offline callers/tests);
    yahoo_timeout_s bounds how long the probe may block doctor.
    """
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
    add("broker", True, "built-in paper simulator (all markets)")
    add("alert channels", True,
        "database" + (" + desktop pop-ups" if cfg.desktop_alert_level != "off" else ""))
    try:
        trades = db.all_trades()
        orders = db.recent("orders", 1)
        add("database readable", True, f"{len(trades)} trades, {len(orders)} recent order rows")
    except Exception as e:  # noqa: BLE001
        add("database readable", False, str(e))
    try:
        db_ok, db_detail = db.integrity_check()
        add("database integrity", db_ok, db_detail)
    except Exception as e:  # noqa: BLE001 -- report it and keep checking the rest
        add("database integrity", False, str(e))
    # Network: can this machine reach Yahoo at all? Timeout-guarded so a
    # dead connection delays doctor by seconds, never hangs it.
    if check_yahoo:
        yahoo_ok, yahoo_detail = _probe_yahoo(yahoo_timeout_s)
        add("yahoo reachability", yahoo_ok, yahoo_detail)
    # Prices: how fresh is the newest stored price per market? A closed
    # market is expected to go stale (overnight, weekends, holidays), so
    # freshness only gates markets that are open right now (is_open).
    now = datetime.now(UTC)
    for m in Market:
        name = f"price freshness {m.value}"
        try:
            latest = _latest_price_ts(db, m)
        except Exception as e:  # noqa: BLE001 -- report it and keep checking the rest
            add(name, False, str(e))
            continue
        if not is_open(m, now):
            detail = f"market closed; latest price {latest}"
            age = _age_s(latest, now) if latest else None
            if latest and age is not None:
                detail += f" ({_fmt_age(age)})"
            elif not latest:
                detail = "market closed; no prices stored yet"
            add(name, True, detail)
        elif not latest:
            add(name, False, "no prices stored yet while market open")
        else:
            age = _age_s(latest, now)
            if age is None:
                add(name, False, f"latest price timestamp unparseable: {latest}")
            elif age <= PRICE_FRESH_WITHIN_S:
                add(name, True, f"latest price {latest} ({_fmt_age(age)})")
            else:
                add(name, False, f"latest price {latest} ({_fmt_age(age)}), stale while market open")
    # Runtime state: core liveness and the safety switches.
    if engine is not None:
        beat = last_beat(db)
        if is_alive(db):
            add("core alive", True, f"heartbeat recent (last beat {beat})")
        elif beat:
            add("core alive", True, f"not running (last beat {beat}; start with: python main.py run)")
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
