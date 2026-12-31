"""Liveness heartbeat: stamps core_alive in the database state."""

from __future__ import annotations

from datetime import UTC, datetime

from .db import DB, now_iso


def ping(db: DB) -> None:
    """Mark the core alive."""
    db.set_state("core_alive", now_iso())


def last_beat(db: DB) -> str | None:
    """Most recent heartbeat timestamp (ISO string), or None if never pinged."""
    return db.get_state("core_alive")


def is_alive(db: DB, within_s: float = 300) -> bool:
    raw = last_beat(db)
    if not raw:
        return False
    try:
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return (datetime.now(UTC) - ts).total_seconds() < within_s
    except (ValueError, TypeError):
        return False
