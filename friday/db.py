"""SQLite storage for FRIDAY.

The schema is intentionally identical to the historical friday.db so an existing
database keeps every order, price, sentiment row and state key untouched.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, market TEXT,
    symbol TEXT, side TEXT, qty INTEGER, price REAL, stop_loss REAL,
    status TEXT, reason TEXT, broker_order_id TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS prices(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, market TEXT, symbol TEXT, price REAL);
CREATE TABLE IF NOT EXISTS scoreboard(
    day TEXT, market TEXT, friday REAL, hold REAL,
    PRIMARY KEY(day, market));
CREATE TABLE IF NOT EXISTS sentiment(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, market TEXT, symbol TEXT,
    score REAL, label TEXT, reason TEXT, n_headlines INTEGER);
CREATE TABLE IF NOT EXISTS trades(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, market TEXT, symbol TEXT, qty INTEGER,
    entry REAL, exit REAL, pnl REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS state(
    key TEXT PRIMARY KEY, value TEXT);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _qty_value(qty) -> int | float:
    """Store whole quantities as ints (unchanged display) and fractional
    quantities (crypto) as floats instead of truncating them to 0."""
    f = float(qty)
    return int(f) if f.is_integer() else f


def today_utc() -> date:
    """Today's date in UTC — the single 'today' for every day-keyed query.

    All timestamps stored by this module are UTC ISO strings (see now_iso),
    and trades_on()/price queries match on substr(ts, 1, 10). Every caller
    that needs "today" for such a query must use this helper, never the
    local date.today(), or the two disagree around midnight local time.
    """
    return datetime.now(UTC).date()


class DB:
    def __init__(self, path: str = "friday.db"):
        self.path = path
        self._lock = threading.Lock()
        # check_same_thread=False: job threads (scheduler) and the engine all use
        # this one connection; every access is serialized through self._lock instead.
        self._conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---------- low level ----------

    def _exec(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def close(self):
        with self._lock:
            self._conn.close()

    # ---------- events ----------

    def log(self, level: str, msg: str) -> None:
        self._exec("INSERT INTO events(ts, level, msg) VALUES(?,?,?)", (now_iso(), level, msg))

    def recent(self, table: str, n: int = 10) -> list[tuple]:
        if table not in ("events", "orders", "trades", "sentiment", "prices"):
            return []
        return [tuple(r) for r in self._query(f"SELECT * FROM {table} ORDER BY id DESC LIMIT ?", (n,))]

    # ---------- orders ----------

    def record_order(self, market: str, symbol: str, side: str, qty, price, stop_loss,
                     status: str, reason: str, broker_order_id: str = "", source: str = "") -> int:
        cur = self._exec(
            "INSERT INTO orders(ts, market, symbol, side, qty, price, stop_loss, status, reason,"
            " broker_order_id, source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), str(market), symbol, side, _qty_value(qty), float(price),
             float(stop_loss) if stop_loss is not None else None, status, reason,
             broker_order_id, source))
        return int(cur.lastrowid)

    # ---------- prices ----------

    def record_prices(self, market: str, rows: dict[str, float]) -> int:
        """rows: {symbol: price}. Stores one row per symbol; returns count stored."""
        ts = now_iso()
        with self._lock:
            self._conn.executemany(
                "INSERT INTO prices(ts, market, symbol, price) VALUES(?,?,?,?)",
                [(ts, str(market), sym, float(px)) for sym, px in rows.items()])
            self._conn.commit()
        return len(rows)

    def last_prices(self, market: str) -> dict[str, float]:
        rows = self._query(
            "SELECT symbol, price FROM prices WHERE market=? "
            "AND id = (SELECT MAX(id) FROM prices p2 WHERE p2.market=prices.market AND p2.symbol=prices.symbol)",
            (str(market),))
        return {r["symbol"]: r["price"] for r in rows}

    def price_history(self, market: str, symbol: str) -> list[tuple[str, float]]:
        rows = self._query(
            "SELECT ts, price FROM prices WHERE market=? AND symbol=? ORDER BY id", (str(market), symbol))
        return [(r["ts"], r["price"]) for r in rows]

    def first_price_rows(self) -> list[tuple[str, str, float, str]]:
        """One row per (day, market, symbol): the first recorded price that day.

        Used by the sentiment-check experiment to compare sentiment with the
        next day's move.
        """
        rows = self._query(
            "SELECT substr(ts,1,10) AS d, market, symbol, price FROM prices "
            "WHERE id = (SELECT MIN(id) FROM prices p2 "
            "WHERE substr(p2.ts,1,10)=substr(prices.ts,1,10) AND p2.market=prices.market "
            "AND p2.symbol=prices.symbol) ORDER BY d")
        return [(r["d"], r["market"], r["symbol"], r["price"]) for r in rows]

    # ---------- sentiment ----------

    def record_sentiment(self, market: str, symbol: str, score: float, label: str,
                         reason: str, n_headlines: int) -> None:
        self._exec(
            "INSERT INTO sentiment(ts, market, symbol, score, label, reason, n_headlines) "
            "VALUES(?,?,?,?,?,?,?)",
            (now_iso(), str(market), symbol, float(score), label, reason, int(n_headlines)))

    def sentiment_rows(self) -> list[tuple]:
        return [tuple(r) for r in self._query("SELECT * FROM sentiment ORDER BY id")]

    # ---------- trades ----------

    def record_trade(self, market: str, symbol: str, qty, entry: float, exit: float,
                     pnl: float, reason: str) -> int:
        cur = self._exec(
            "INSERT INTO trades(ts, market, symbol, qty, entry, exit, pnl, reason) VALUES(?,?,?,?,?,?,?,?)",
            (now_iso(), str(market), symbol, _qty_value(qty), float(entry), float(exit), float(pnl), reason))
        return int(cur.lastrowid)

    def all_trades(self) -> list[tuple]:
        return [tuple(r) for r in self._query("SELECT * FROM trades ORDER BY id")]

    def trades_on(self, day: str) -> list[tuple]:
        return [tuple(r) for r in self._query(
            "SELECT * FROM trades WHERE substr(ts,1,10)=? ORDER BY id", (day,))]

    def backfill_trades(self) -> int:
        """One-off migration hook. Trades are written on exit, so there is nothing
        to rebuild; returns the number of trade rows (for the report command)."""
        return len(self.all_trades())

    # ---------- scoreboard ----------

    def record_scoreboard(self, day: str, market: str, friday: float, hold: float) -> None:
        self._exec(
            "INSERT OR REPLACE INTO scoreboard(day, market, friday, hold) VALUES(?,?,?,?)",
            (day, str(market), float(friday), float(hold)))

    def scoreboard_rows(self, days: int = 30) -> list[tuple]:
        return [tuple(r) for r in self._query(
            "SELECT * FROM scoreboard ORDER BY day DESC, market LIMIT ?", (days,))]

    # ---------- state ----------

    def get_state(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM state WHERE key=?", (key,))
        if not rows:
            return default
        return rows[0]["value"]

    def set_state(self, key: str, value: Any) -> None:
        self._exec("INSERT OR REPLACE INTO state(key, value) VALUES(?,?)", (key, str(value)))

    def get_state_json(self, key: str, default: Any = None) -> Any:
        raw = self.get_state(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return default

    def set_state_json(self, key: str, value: Any) -> None:
        self.set_state(key, json.dumps(value))

    # ---------- backup / restore ----------

    def backup_to(self, dest_dir: str, keep_days: int = 14) -> tuple[str, int]:
        """Write a timestamped online backup into dest_dir; prune old ones.

        Returns (path, pruned_count). Safe while other threads use this
        connection: the copy uses SQLite's online-backup API under the DB
        lock (same mechanism as deploy/backup.sh). The file just written
        is never pruned by this call.
        """
        os.makedirs(dest_dir, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        out = os.path.join(dest_dir, f"friday-{stamp}.db")
        suffix = 2
        while os.path.exists(out):  # same-second backups must not overwrite each other
            out = os.path.join(dest_dir, f"friday-{stamp}-{suffix}.db")
            suffix += 1
        dst = sqlite3.connect(out)
        try:
            with self._lock:
                self._conn.backup(dst)
            # Standalone single file: no -wal/-shm sidecars left next to backups.
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
        pruned = 0
        cutoff = time.time() - keep_days * 86400
        for name in os.listdir(dest_dir):
            if name.startswith("friday-") and name.endswith(".db"):
                path = os.path.join(dest_dir, name)
                if path == out:
                    continue
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        pruned += 1
                except OSError:
                    continue
        return out, pruned

    def restore_from(self, src_path: str) -> None:
        """Replace this database's contents with the backup at src_path.

        Validates first (FRIDAY tables present, integrity_check ok) and
        raises ValueError without touching anything if the file is not a
        usable FRIDAY backup. The copy uses SQLite's backup API under the
        lock, so this connection stays valid afterwards. Callers should
        stop the running core first: in-memory engine state would be stale.
        """
        if not os.path.isfile(src_path):
            raise ValueError(f"backup file not found: {src_path}")
        if self.path != ":memory:" and os.path.realpath(src_path) == os.path.realpath(self.path):
            raise ValueError("refusing to restore a database onto itself")
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "prices" not in tables or "state" not in tables:
                raise ValueError(f"not a FRIDAY backup (missing friday tables): {src_path}")
            bad = [r[0] for r in src.execute("PRAGMA integrity_check") if r[0] != "ok"]
            if bad:
                raise ValueError(f"backup failed integrity check: {bad[0]}")
            with self._lock:
                src.backup(self._conn)
                self._conn.commit()
        finally:
            src.close()

    def integrity_check(self) -> tuple[bool, str]:
        """SQLite PRAGMA integrity_check: (True, "ok") or (False, first problem)."""
        bad = [str(r[0]) for r in self._query("PRAGMA integrity_check") if r[0] != "ok"]
        return (False, bad[0]) if bad else (True, "ok")
