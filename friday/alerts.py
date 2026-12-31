"""Alert delivery channels: desktop pop-ups on this PC (Windows)."""

from __future__ import annotations

import threading


class DesktopChannel:
    """Pop-up on the local PC. Windows-only; elsewhere it is a no-op that still reports success."""

    def __init__(self, level: str = "critical", background: bool = True):
        self.level = level
        self.background = background

    def __call__(self, level: str, msg: str) -> None:
        import sys

        if sys.platform != "win32":
            return  # nothing to pop up with; the event is still in the database
        if level != "critical" and self.level != "all":
            return  # by default only critical alerts pop up
        text = f"FRIDAY {level}: {msg}"
        if self.background:
            threading.Thread(target=self._popup_quiet, args=(text,), daemon=True).start()
        else:
            self._popup(text)

    def _popup_quiet(self, text: str) -> None:
        try:
            self._popup(text)
        except Exception:  # noqa: BLE001, S110
            pass

    def _popup(self, text: str) -> None:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "FRIDAY", 0x40)  # MB_ICONINFORMATION
