"""The alert fan-out: the database is the always-on record, channels are the delivery.

Delivery rule: warn and critical always reach every channel; routine "info"
messages only go out when explicitly marked important (fills, summaries, stop-outs).
"""

from __future__ import annotations

from .db import DB


class Notifier:
    def __init__(self, db: DB, channels: list | None = None):
        self.db = db
        self.channels: list = list(channels or [])

    def send(self, level: str, msg: str, important: bool = False) -> None:
        """Record the event, then try every channel. A broken channel never breaks the run."""
        self.db.log(level, msg)
        deliver = level in ("warn", "critical") or important
        if not deliver:
            return
        for ch in self.channels:
            try:
                ch(level, msg)
            except Exception as e:  # noqa: BLE001 - alerts must never crash the core
                self.db.log("warn", f"alert channel {type(ch).__name__} failed: {type(e).__name__}: {e}")
