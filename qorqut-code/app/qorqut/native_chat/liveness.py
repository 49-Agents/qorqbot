"""Whether the process a binding was made for is still there. What cannot be read is ``unknown``, never ``dead``."""

from __future__ import annotations

import os

from qorqut.bootstrap import codex_session
from qorqut_system import platform

ALIVE, DEAD, UNKNOWN = "alive", "dead", "unknown"
OPEN, ASLEEP, OFF, UNAVAILABLE = "open", "asleep", "off", "unavailable"


def _process(pid, started) -> str:
    family = platform.family()
    if family == "mac":
        from qorqut import process_info
        zombie, token = process_info.is_zombie(pid), process_info.start_token(pid)
    elif family == "windows":
        from qorqut_system import processes
        zombie, token = processes.is_zombie(pid), processes.start_token(pid)
    else:
        fields = (codex_session.PROC_ROOT / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        zombie = fields[0] == "Z"
        token = None if zombie else fields[19]
    return DEAD if zombie or token != started else ALIVE


def _writer_lock(pid, descriptor, device, inode) -> str:
    root = codex_session.PROC_ROOT / str(pid)
    current = (root / "fd" / descriptor).stat()
    if (current.st_dev, current.st_ino) != (int(device), int(inode)):
        return DEAD
    for line in (root / "fdinfo" / descriptor).read_text().splitlines():
        fields = line.split()
        if fields[:1] == ["lock:"] and fields[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(pid)]:
            major, minor, locked = fields[6].split(":")
            held = int(major, 16), int(minor, 16), int(locked)
            return ALIVE if held == (os.major(current.st_dev), os.minor(current.st_dev), current.st_ino) else DEAD
    return DEAD


def _numbers(parts) -> bool:
    return all(part.isascii() and part.isdigit() for part in parts)


def state(pid, started, owner=None) -> str:
    """``started`` is the process's start ticks. An ``owner`` ``pid:ticks:fd:dev:inode`` is a shared Codex thread, alive only
    while it holds that writer lock."""
    if type(pid) is not int or not isinstance(started, str):
        return UNKNOWN
    parts = owner.split(":") if isinstance(owner, str) else []
    try:
        found = _process(pid, started)
        if found == DEAD or len(parts) != 5:
            return found
        if parts[:2] != [str(pid), started] or not _numbers(parts) or platform.family() != "linux":
            return UNKNOWN  # only Linux shows who holds a lock
        return _writer_lock(pid, *parts[2:])
    except (FileNotFoundError, ProcessLookupError):
        return DEAD
    except (OSError, IndexError, ValueError):
        return UNKNOWN


def of_binding(binding: dict) -> str:
    return state(binding.get("pid"), binding.get("started"), binding.get("owner"))


def managed_host(owner) -> tuple[int, str] | None:
    """Of ``host:<pid>:<start ticks>``."""
    parts = owner.split(":") if isinstance(owner, str) else []
    return (int(parts[1]), parts[2]) if len(parts) == 3 and parts[0] == "host" and _numbers(parts[1:]) else None


def worst(*answers: str) -> str:
    return next((answer for answer in (DEAD, UNKNOWN) if answer in answers), ALIVE)


def of_session(row: dict) -> str:
    client = state(row["process_pid"], row["process_started"])
    if row["transport"] != "managed":
        return client
    host = managed_host(row["owner"])
    return worst(client, state(*host) if host else UNKNOWN)


def availability(*, open_session: bool, desired_state: str | None, can_open: bool) -> str:
    if open_session:
        return OPEN
    if desired_state == "stopped":
        return OFF
    return ASLEEP if can_open and desired_state != "paused" else UNAVAILABLE
