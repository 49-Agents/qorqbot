"""What a supervisor needs to know about the one process it started: how to start it, whether it is still the same
process, how it stops itself, and whether a lock file it would hold is free.

Nothing here looks for a process by name or in a list, and nothing here signals a process the caller names: the only
process this module stops is the one that calls it. An observation that cannot be made raises
``ObservationUnavailable``; it is never reported as gone, free or busy.
"""

from __future__ import annotations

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
    """The process or the lock could not be read or verified, so nothing is known about it."""


class NotThisProcess(LayerError):
    """The process asked to stop itself is not the one the caller confirmed."""


class BirthState(Enum):
    """What became of a process whose birth was recorded."""

    LIVE = "live"
    GONE = "gone"
    DIFFERENT = "different"     # the process id now belongs to another process


def _check_pid(pid):
    if type(pid) is not int:
        raise TypeError("A process id must be an int")
    if not 0 < pid <= (0xFFFFFFFF if _WINDOWS else 0x7FFFFFFF):
        raise ValueError("The process id is out of range")


@dataclass(frozen=True)
class ProcessBirth:
    """One process and no later one with its id: the id, and the text ``processes.identity`` gives for it."""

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
    """A lock file as it was at one moment. ``identity`` is its ``(device, inode)``."""

    identity: tuple[int, int]
    free: bool


def launch_options() -> dict:
    """The ``subprocess.Popen`` options for a supervised process.

    On Unix there are none, so the process stays in the caller's process group and ends with it. On Windows it gets a
    process group of its own and no console window."""
    return {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW} if _WINDOWS else {}


def _confirmed_gone(pid) -> bool:
    """Whether the system itself says there is no such process. A missing ``/proc`` entry does not say so, because
    ``/proc`` can hide a process. This sends no signal. The Windows layer reports a process that is gone itself."""
    if _WINDOWS:
        return False
    try:
        os.getsid(pid)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def read_birth(pid) -> ProcessBirth:
    """The birth of the live process ``pid``.

    ``ProcessLookupError`` when it is gone, which includes a process that ended and is not reaped yet;
    ``ObservationUnavailable`` when it cannot be read, or changed while it was read.

    Limits on Windows: the system may round a process id down to a multiple of four, so an id no process has can answer
    with the birth of its neighbour; and the boot time in the identity may move when the clock is set, so a live
    process can then read as ``DIFFERENT``."""
    _check_pid(pid)
    try:
        before = processes.identity(pid)
        ended = processes.is_zombie(pid)
        after = processes.identity(pid)
    except ProcessLookupError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the process was not read
        if _confirmed_gone(pid):
            raise ProcessLookupError(errno.ESRCH, "The process is gone") from exc
        raise ObservationUnavailable("The process cannot be read") from exc
    if ended:
        raise ProcessLookupError(errno.ESRCH, "The process has ended")
    if before != after:
        raise ObservationUnavailable("The process changed while it was read")
    return ProcessBirth(pid, after)


def own_birth() -> ProcessBirth:
    """The birth of the calling process. A supervised program records this itself, because the id its supervisor got
    can be that of a launcher which started the program as its own child."""
    try:
        return read_birth(os.getpid())
    except ProcessLookupError as exc:
        raise ObservationUnavailable("This process cannot be read") from exc


def observe_birth(expected: ProcessBirth) -> BirthState:
    """What became of the process ``expected`` names; ``ObservationUnavailable`` when that cannot be read.

    ``GONE`` and ``DIFFERENT`` say nothing about a lock the process held. Only ``probe_lock`` does."""
    if not isinstance(expected, ProcessBirth):
        raise TypeError("A recorded process birth is needed")
    try:
        found = read_birth(expected.pid)
    except ProcessLookupError:
        return BirthState.GONE
    return BirthState.LIVE if found == expected else BirthState.DIFFERENT


def terminate_self(expected: ProcessBirth) -> None:
    """Ask the calling process to stop through its own ``SIGTERM`` handler, once it is confirmed to be ``expected``.

    ``NotThisProcess`` when it is another process and ``ObservationUnavailable`` when it cannot tell; neither sends
    anything. This is a request: the process may still be running when the call returns, so a supervisor checks its
    exit and its lock separately. With no handler installed the process ends without cleanup: by ``SIGTERM`` on Unix,
    and with a status that is not zero on Windows."""
    if not isinstance(expected, ProcessBirth):
        raise TypeError("A recorded process birth is needed")
    if expected.pid != os.getpid() or own_birth() != expected:
        raise NotThisProcess("The confirmed process is not this one")
    if _WINDOWS:
        signal.raise_signal(signal.SIGTERM)     # os.kill ends a Windows process at once, without its handler
    else:
        os.kill(os.getpid(), signal.SIGTERM)


def _take(handle) -> bool:
    """Take the exclusive lock without waiting. False only when the lock call itself says another holder has it."""
    if not _WINDOWS:
        try:
            handle.acquire(exclusive=True, wait=False)
        except BlockingIOError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            return False
        return True
    # ``LockFile`` locks a byte far past the content on Windows; the programs probed here lock the first one. The C
    # library's own call gives one error for a held lock and for a refused one, so the system is asked directly.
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
    """Let go of what ``_take`` took; raises when the system refuses."""
    if not _WINDOWS:
        handle.release()
        return
    import ctypes
    from . import locks_windows as windows
    first = windows._OVERLAPPED()
    if not windows._api().UnlockFileEx(windows._stream_handle(handle.descriptor), 0, 1, 0, ctypes.byref(first)):
        raise OSError(ctypes.get_last_error(), "The lock was not released")


def probe_lock(directory, name) -> LockProbe:
    """Whether the lock file ``name`` in ``directory`` is free, for programs that hold an exclusive ``flock`` on Unix or
    lock the first byte on Windows, as the email engine does on ``<database>.lock``.

    The file is never created: ``FileNotFoundError`` when it is missing. A file that cannot be opened, locked, unlocked
    or verified, is not a regular file, is a link, or is no longer the one the name leads to raises
    ``ObservationUnavailable``, whether the lock was free or busy.

    The answer is for one moment and reserves nothing. A free lock is held for that moment, so a program that starts
    just then fails to take it: do not probe while starting one. ``identity`` tells files apart only while both exist,
    because a file made after another was deleted can get the same inode, and a device number can change at a
    restart (see ``qorqut_system.identity``)."""
    if type(name) is not str:
        raise TypeError("A lock file name must be text")
    if name in ("", ".", "..") or any(mark in name for mark in ("/\0\\:" if _WINDOWS else "/\0")):
        raise ValueError("A lock file name must be a plain file name")
    try:
        handle = locks.open_lock(directory, name, create=False, write=True, regular=True, nonblock=True)
    except FileNotFoundError:
        raise
    except (OSError, LayerError) as exc:
        raise ObservationUnavailable("The lock file cannot be opened") from exc
    try:
        try:
            handle.verify()         # here and not in the open, so a name that vanishes is not taken for a missing file
            free = _take(handle)
            try:
                handle.verify()
            finally:
                if free:
                    _let_go(handle)
        finally:
            handle.close()
    except (OSError, LayerError) as exc:
        raise ObservationUnavailable("The lock file cannot be verified") from exc
    return LockProbe(handle.identity, free)
