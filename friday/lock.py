"""Single-instance locks so two FRIDAY windows never run at once."""

from __future__ import annotations

import os
import sys


class SingleInstance:
    """An OS-level exclusive lock on a file. On POSIX: fcntl.flock; on Windows: msvcrt.locking."""

    def __init__(self, path: str):
        self.path = path
        self._fh = None
        self._held = False

    def acquire(self) -> bool:
        if self._held:
            return True
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._fh = open(self.path, "a+")  # noqa: SIM115 -- handle stays open while lock held
        except OSError:
            return False
        if sys.platform == "win32":
            try:
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                self._held = True
                return True
            except (OSError, ValueError):
                self._fh.close()
                self._fh = None
                return False
        try:
            import fcntl

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._held = True
            return True
        except OSError:
            self._fh.close()
            self._fh = None
            return False

    def release(self) -> None:
        if not self._held or self._fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None
        self._held = False
