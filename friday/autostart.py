"""Windows autostart via the Run registry key (Windows only)."""

from __future__ import annotations

import os
import sys

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_NAME = "FRIDAY"


def _reg(*args):
    import subprocess

    return subprocess.run(["reg", *args], capture_output=True, text=True, check=False)


def _value() -> str | None:
    r = _reg("query", _RUN_KEY, "/v", _NAME)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if line.strip().startswith(_NAME):
            parts = line.split(None, 2)
            if len(parts) >= 3:
                return parts[2].strip()
    return None


def is_enabled() -> bool:
    return sys.platform == "win32" and _value() is not None


def enable(app_dir: str) -> str:
    if sys.platform != "win32":
        raise OSError("autostart is Windows-only")
    target = os.path.join(app_dir, "START_FRIDAY.bat")
    if not os.path.exists(target):
        raise FileNotFoundError(f"missing {target}")
    r = _reg("add", _RUN_KEY, "/v", _NAME, "/t", "REG_SZ", "/d", f'"{target}"')
    if r.returncode != 0:
        raise OSError(r.stderr.strip() or "registry error")
    return target


def disable() -> bool:
    if sys.platform != "win32":
        return False
    r = _reg("delete", _RUN_KEY, "/v", _NAME, "/f")
    return r.returncode == 0
