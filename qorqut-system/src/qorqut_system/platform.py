from __future__ import annotations

import os
import platform as _python
import sys

FAMILIES = ("linux", "mac", "windows", "other")
KERNEL_RELEASE = "/proc/version"


def family() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    return {"darwin": "mac", "win32": "windows", "cygwin": "windows", "msys": "windows"}.get(sys.platform, "other")


def machine() -> str:
    return _python.machine()


def system_name() -> str:
    return _python.system()


def host_kind(kernel_release=KERNEL_RELEASE) -> str:
    if family() == "windows":
        return "windows"
    if os.uname().sysname == "Darwin":
        return "darwin"
    try:
        with open(kernel_release) as release:
            if "microsoft" in release.read().lower():
                return "wsl"
    except OSError:
        pass
    return "linux"
