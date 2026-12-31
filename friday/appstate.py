"""State for the FRIDAY app window (last active, briefing throttle)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta


class AppState:
    def __init__(self, path: str):
        self.path = path
        self.last_active: str = ""
        self.briefed_until: str = ""
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.last_active = data.get("last_active", "")
            self.briefed_until = data.get("briefed_until", "")
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"last_active": self.last_active,
                           "briefed_until": self.briefed_until}, f)
        except OSError:
            pass

    def touch(self) -> None:
        self.last_active = datetime.now(UTC).isoformat(timespec="seconds")
        self._save()

    def mark_briefed(self) -> None:
        """Start the briefing throttle: briefed_until is when the next full
        briefing is allowed again (10 minutes from now). The assistant
        checks this before generating another briefing. (Values written by
        older builds held the last-briefed time instead; those are in the
        past by the time they are read, so they simply never throttle.)"""
        self.briefed_until = (datetime.now(UTC) + timedelta(minutes=10)).isoformat(timespec="seconds")
        self._save()
