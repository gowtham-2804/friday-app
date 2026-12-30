"""Alert delivery channels: email (Gmail app password) and desktop pop-ups (Windows)."""

from __future__ import annotations

import smtplib
import threading
from email.mime.text import MIMEText

_LEVEL_ICON = {"info": "ℹ️", "warn": "⚠️", "critical": "🚨"}


class EmailChannel:
    """SMTP over SSL to Gmail using an app password. Sends in the background by default."""

    def __init__(self, user: str, password: str, to: str = "", background: bool = True):
        self.user = user
        self.password = password
        self.to = to or user
        self.background = background

    def __call__(self, level: str, msg: str) -> None:
        subject = f"FRIDAY {_LEVEL_ICON.get(level, '📢')} alert"
        body = f"{msg}\n\n(FRIDAY paper-trading alert, {level} level)"
        if self.background:
            threading.Thread(target=self._send_quiet, args=(subject, body), daemon=True).start()
        else:
            self._send(subject, body)  # foreground: let failures surface (alert-test)

    def _send_quiet(self, subject: str, body: str) -> None:
        # Background delivery must never take the trading run down; the event
        # is already safely in the database. The Notifier also guards us.
        try:
            self._send(subject, body)
        except Exception:
            pass

    def _send(self, subject: str, body: str) -> None:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = self.user
        msg["To"] = self.to
        # app passwords only work over SSL on smtp.gmail.com:465
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(self.user, self.password)
            s.sendmail(self.user, [self.to], msg.as_string())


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
        except Exception:
            pass

    def _popup(self, text: str) -> None:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "FRIDAY", 0x40)  # MB_ICONINFORMATION
