"""Keep the PC awake while FRIDAY runs (Windows only; no-op elsewhere)."""

from __future__ import annotations

import sys

_active = False


def _set_state(state: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(state))
    except Exception:  # noqa: BLE001
        return False


def keep_awake() -> bool:
    """Ask the OS not to sleep. Returns True if the OS honored it (Windows only)."""
    global _active
    if sys.platform != "win32":
        _active = False
        return False
    _active = _set_state(0x80000002)  # ES_CONTINUOUS | ES_DISPLAY_REQUIRED
    return _active


def allow_sleep() -> None:
    """Release the awake request made by keep_awake()."""
    global _active
    if _active:
        _set_state(0x80000000)  # ES_CONTINUOUS alone clears the request
        _active = False
