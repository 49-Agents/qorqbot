"""An observation that cannot be made raises ``ObservationUnavailable``: never reported as gone, free or busy."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import Enum
import errno
import os
import signal
import sys

from . import locks, processes
from .errors import LayerError

__all__ = ["BirthState", "LockProbe", "NotThisProcess", "ObservationUnavailable", "ProcessBirth", "launch_options",
           "observe_birth", "own_birth", "probe_lock", "read_birth", "terminate_self"]

_WINDOWS = sys.platform == "win32"
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000


class ObservationUnavailable(LayerError):
    pass


class NotThisProcess(LayerError):
    pass


class BirthState(Enum):
    LIVE = "live"
    GONE = "gone"
    DIFFERENT = "different"     # the pid belongs to another process now


def _check_pid(pid):
    if type(pid) is not int:
        raise TypeError("A process id must be an int")
    if not 0 < pid <= (0xFFFFFFFF if _WINDOWS else 0x7FFFFFFF):
        raise ValueError("The process id is out of range")


@dataclass(frozen=True)
class ProcessBirth:
    pid: int
    identity: str

    def __post_init__(self):
        _check_pid(self.pid)
        if type(self.identity) is not str:
            raise TypeError("A process identity must be text")
        if not self.identity:
            raise ValueError("A process identity must not be empty")


@dataclass(frozen=True)
class LockProbe:
    """``identity`` is the lock file's ``(device, inode)``."""

    identity: tuple[int, int]
    free: bool


def launch_options() -> dict:
    """For ``subprocess.Popen``: on Unix the process stays in the caller's group and ends with it."""
    return {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW} if _WINDOWS else {}


def _confirmed_gone(pid):
    # A missing /proc entry is no proof, because /proc can hide a process. Windows reports a gone one itself.
    if not _WINDOWS:
        try:
            os.getsid(pid)
        except ProcessLookupError:
            return True
        except OSError:
            pass
    return False


def read_birth(pid) -> ProcessBirth:
    _check_pid(pid)
    try:
        born = processes.identity(pid)
        ended = processes.is_zombie(pid)
        again = processes.identity(pid)
    except ProcessLookupError:
        raise
    except Exception as error:
        if _confirmed_gone(pid):
            raise ProcessLookupError(errno.ESRCH, "The process is gone") from error
        raise ObservationUnavailable("The process cannot be read") from error
    if ended:
        raise ProcessLookupError(errno.ESRCH, "The process has ended")
    if born != again:
        raise ObservationUnavailable("The process changed while it was read")
    return ProcessBirth(pid, again)


def own_birth() -> ProcessBirth:
    try:
        return read_birth(os.getpid())
    except ProcessLookupError as error:
        raise ObservationUnavailable("This process cannot be read") from error


def _require_birth(expected):
    if not isinstance(expected, ProcessBirth):
        raise TypeError("A recorded process birth is needed")


def observe_birth(expected: ProcessBirth) -> BirthState:
    _require_birth(expected)
    try:
        return BirthState.LIVE if read_birth(expected.pid) == expected else BirthState.DIFFERENT
    except ProcessLookupError:
        return BirthState.GONE


def terminate_self(expected: ProcessBirth) -> None:
    _require_birth(expected)
    if expected.pid != os.getpid() or own_birth() != expected:
        raise NotThisProcess("The confirmed process is not this one")
    if _WINDOWS:
        signal.raise_signal(signal.SIGTERM)     # os.kill would end a Windows process without its handler
    else:
        os.kill(os.getpid(), signal.SIGTERM)


def _take(handle):
    if not _WINDOWS:
        try:
            handle.acquire(exclusive=True, wait=False)
        except BlockingIOError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
        return True
    # ``LockFile`` locks a byte far past the content on Windows; the programs probed here lock the first one.
    import ctypes
    from . import locks_windows as windows
    flags = windows._LOCKFILE_EXCLUSIVE_LOCK | windows._LOCKFILE_FAIL_IMMEDIATELY
    first = windows._OVERLAPPED()
    if windows._api().LockFileEx(windows._stream_handle(handle.descriptor), flags, 0, 1, 0, ctypes.byref(first)):
        return True
    number = ctypes.get_last_error()
    if number == windows._ERROR_LOCK_VIOLATION:
        return False
    raise OSError(number, "The lock was refused")


def _let_go(handle):
    if not _WINDOWS:
        handle.release()
        return
    import ctypes
    from . import locks_windows as windows
    first = windows._OVERLAPPED()
    if not windows._api().UnlockFileEx(windows._stream_handle(handle.descriptor), 0, 1, 0, ctypes.byref(first)):
        raise OSError(ctypes.get_last_error(), "The lock was not released")


def probe_lock(directory, name) -> LockProbe:
    """A free lock is held for a moment: a program that starts just then fails to take it."""
    if type(name) is not str:
        raise TypeError("A lock file name must be text")
    if name in ("", ".", "..") or not set(name).isdisjoint("/\0\\:" if _WINDOWS else "/\0"):
        raise ValueError("A lock file name must be a plain file name")
    try:
        handle = locks.open_lock(directory, name, create=False, write=True, regular=True, nonblock=True)
    except FileNotFoundError:
        raise
    except (OSError, LayerError) as error:
        raise ObservationUnavailable("The lock file cannot be opened") from error
    try:
        with closing(handle):
            handle.verify()     # not in the open, where a name that vanishes would read as a missing file
            free = _take(handle)
            try:
                handle.verify()
            finally:
                if free:
                    _let_go(handle)
    except (OSError, LayerError) as error:
        raise ObservationUnavailable("The lock file cannot be verified") from error
    return LockProbe(handle.identity, free)
