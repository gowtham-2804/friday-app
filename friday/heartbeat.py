"""Liveness heartbeat: stamps core_alive and pings healthchecks.io if configured."""

from __future__ import annotations

from datetime import datetime, timezone

import requests

from .config import Config
from .db import DB, now_iso


def ping(cfg: Config, db: DB) -> None:
    """Mark the core alive. If HEALTHCHECK_URL is set, ping the external monitor."""
    db.set_state("core_alive", now_iso())
    if cfg.healthcheck_url:
        try:
            requests.get(cfg.healthcheck_url, timeout=10)
        except Exception as e:
            db.log("warn", f"healthcheck ping failed: {type(e).__name__}: {e}")


def last_beat(db: DB) -> str | None:
    return db.get_state("core_alive")


def is_alive(db: DB, within_s: float = 300) -> bool:
    raw = db.get_state("core_alive")
    if not raw:
        return False
    try:
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() < within_s
    except (ValueError, TypeError):
        return False
