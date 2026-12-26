"""Whole-file locks on Windows, through ``LockFileEx``.

The system locks byte ranges rather than whole files, so this locks the first byte: two processes that lock that byte
of the same file hold each other off, which is what a lock file is for. An exclusive lock is ``LOCKFILE_EXCLUSIVE_LOCK``
and a shared lock is the same call without it; a caller that does not wait adds ``LOCKFILE_FAIL_IMMEDIATELY`` and gets
``BlockingIOError`` at once, and a caller that waits is held until the other holder lets go. A lock ends with its
handle, and this closes a handle after unlocking it explicitly.

A lock file is opened once as a ``LockFile``; the simple callers use ``lock()``. A caller that opened its own lock file
hands the file, or its descriptor, to the layer for the lock alone and keeps its own open.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import errno
import os
from pathlib import Path
import stat

from .errors import PrivateFileError

_NOINHERIT = getattr(os, "O_NOINHERIT", 0)

_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_ERROR_LOCK_VIOLATION = 33
_ERROR_IO_PENDING = 997
# The range this layer locks: one byte, far past the end of any lock file the product writes. Every holder asks for
# the same one. A Windows byte-range lock is enforced on every read and write of the locked bytes by any other handle,
# while Unix's flock refuses none of the file's own reads and writes; a range past the content keeps the file's bytes
# readable and writable from another handle, as on Unix, and excludes other lockers exactly as before.
_LOCK_LENGTH = 1
_LOCK_OFFSET = 1 << 62

_kernel32 = None


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]


def _api():
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LockFileEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.POINTER(_OVERLAPPED))
    kernel32.LockFileEx.restype = wintypes.BOOL
    kernel32.UnlockFileEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.POINTER(_OVERLAPPED))
    kernel32.UnlockFileEx.restype = wintypes.BOOL
    _kernel32 = kernel32
    return kernel32


def _range():
    """The start of the locked range, as the system reads it: a byte range of a file, which is not its file pointer."""
    made = _OVERLAPPED()
    made.Offset = _LOCK_OFFSET & 0xFFFFFFFF
    made.OffsetHigh = _LOCK_OFFSET >> 32
    return made


def _take(handle, *, exclusive, wait):
    """Take the lock on the range, waiting for it unless the caller asked to fail at once."""
    flags = (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0) | (0 if wait else _LOCKFILE_FAIL_IMMEDIATELY)
    at = _range()
    if _api().LockFileEx(handle, flags, 0, _LOCK_LENGTH, 0, ctypes.byref(at)):
        return
    number = ctypes.get_last_error()
    if number in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
        raise BlockingIOError(errno.EWOULDBLOCK, os.strerror(errno.EWOULDBLOCK))
    raise OSError(number, ctypes.FormatError(number).strip() or "the lock was refused")


def _let_go(handle):
    """Let go of the range; a lock already released by closing the file is not a failure of its own."""
    at = _range()
    return bool(_api().UnlockFileEx(handle, 0, _LOCK_LENGTH, 0, ctypes.byref(at)))


def _path(target, name):
    if isinstance(target, int):
        raise PrivateFileError("A folder passed as a descriptor has no Windows version")
    base = getattr(target, "path", target)
    return Path(base) / name


def _stream_handle(stream):
    """The system handle behind a file object or a descriptor the caller opened itself."""
    import msvcrt
    return msvcrt.get_osfhandle(stream if isinstance(stream, int) else stream.fileno())


class LockFile:
    """An opened lock file: hold it exclusively or shared, waiting or failing at once."""

    def __init__(self, descriptor, identity, target, name):
        self.descriptor = descriptor
        self.identity = identity
        self._target, self._name = target, name
        self._held = False

    def acquire(self, *, exclusive=True, wait=True):
        """Take the lock; ``BlockingIOError`` when ``wait`` is false and another holder has it."""
        try:
            _take(_stream_handle(self.descriptor), exclusive=exclusive, wait=wait)
        except BlockingIOError:
            raise BlockingIOError(errno.EWOULDBLOCK, os.strerror(errno.EWOULDBLOCK),
                                  str(_path(self._target, self._name))) from None
        self._held = True

    def verify(self):
        """Refuse when the name no longer leads to the file this handle opened."""
        named = os.stat(_path(self._target, self._name), follow_symlinks=False)
        if (named.st_dev, named.st_ino) != self.identity:
            raise PrivateFileError("The lock file changed")

    def release(self):
        """Let go of the lock without closing the file."""
        if self._held:
            _let_go(_stream_handle(self.descriptor))
            self._held = False

    def close(self):
        """Let go of any lock still held, then close the file; closing twice does nothing."""
        if self.descriptor is None:
            return
        descriptor, self.descriptor = self.descriptor, None
        if self._held:
            try:
                _let_go(_stream_handle(descriptor))
            except OSError:
                pass
            self._held = False
        os.close(descriptor)


def _open_shared(path, *, write, create, mode=0o600):
    """Open a lock file so another program may replace or delete it, which is what a lock file is for.

    The system's own open shares the file with readers and writers only; a rename over it, or its removal, then fails
    while this handle is open. The lock file is therefore opened by handle with delete sharing and turned into a
    descriptor, so the descriptor's owner can still replace what it locked. A file this call makes takes the private
    access list, as the layer's other created files do, so a lock file is this user's alone whatever folder holds it;
    an existing file keeps the rules it has, as its mode would on Unix, where only the creation sets one."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    import msvcrt
    from .private_files_windows import set_private
    access = 0x80000000 | 0x40000000 if write else 0x80000000
    made = bool(create)
    while True:
        handle = kernel32.CreateFileW(str(path), access, 0x00000007, None, 1 if create else 3, 0x00000080, None)
        if handle in (None, ctypes.c_void_p(-1).value) and create and ctypes.get_last_error() == 80:
            # ERROR_FILE_EXISTS: another program made it first, so this call opens that file as it is.
            handle = kernel32.CreateFileW(str(path), access, 0x00000007, None, 3, 0x00000080, None)
            if handle in (None, ctypes.c_void_p(-1).value) and ctypes.get_last_error() == 2:
                continue                                   # and removed it again: make it here, as O_CREAT would
            made = False
        break
    if handle in (None, ctypes.c_void_p(-1).value):
        number = ctypes.get_last_error()
        if number in (2, 3):
            raise FileNotFoundError(number, ctypes.FormatError(number), str(path))
        raise OSError(number, ctypes.FormatError(number), str(path))
    descriptor = msvcrt.open_osfhandle(handle, (os.O_RDWR if write else os.O_RDONLY) | _NOINHERIT
                                       | getattr(os, "O_BINARY", 0))
    if made:
        try:
            set_private(path)
        except OSError:
            pass                                           # best effort, as the layer's other created files are
    return descriptor


def open_descriptor(target, name, *, write=True):
    """Open a lock file and return its descriptor, with no other step."""
    return _open_shared(_path(target, name), write=write, create=False)


def open_lock(target, name, *, create=True, write=True, mode=0o600, regular=False, verify=False, nonblock=False):
    """Open a lock file.

    The file is created when missing and ``create`` is set. ``write`` is false for a shared lock on an existing file.
    ``regular`` refuses anything but a regular file, where the caller checked that before; ``verify`` also refuses a
    name that no longer leads to the opened file. ``nonblock`` has no form of its own here: a lock file is opened at
    once and the wait belongs to the lock call.
    """
    path = _path(target, name)
    descriptor = _open_shared(path, write=write, create=create, mode=mode)
    try:
        opened = os.fstat(descriptor)
        if regular and not stat.S_ISREG(opened.st_mode):
            raise PrivateFileError("A lock file must be a regular file")
        handle = LockFile(descriptor, (opened.st_dev, opened.st_ino), target, name)
        if verify:
            handle.verify()
    except BaseException:
        os.close(descriptor)
        raise
    return handle


def acquire(stream, *, exclusive=True, wait=True):
    """Take the lock on a file the caller has already opened; ``BlockingIOError`` when it fails at once."""
    try:
        _take(_stream_handle(stream), exclusive=exclusive, wait=wait)
    except BlockingIOError:
        raise BlockingIOError(errno.EWOULDBLOCK, os.strerror(errno.EWOULDBLOCK),
                              getattr(stream, "name", "")) from None


def release(stream):
    """Let go of the lock on a file the caller has already opened."""
    _let_go(_stream_handle(stream))


@contextmanager
def held(stream, *, exclusive=True, wait=True):
    """Hold the lock on a file the caller has already opened, for the caller's block."""
    acquire(stream, exclusive=exclusive, wait=wait)
    try:
        yield
    finally:
        release(stream)


@contextmanager
def lock(directory, name, *, exclusive=True, wait=True, create=True, mode=0o600):
    """Hold a lock on ``directory/name`` for the caller's block; ``BlockingIOError`` when ``wait`` is false."""
    handle = open_lock(directory, name, create=create, write=exclusive or create, mode=mode)
    try:
        handle.acquire(exclusive=exclusive, wait=wait)
        try:
            yield handle
        finally:
            handle.release()
    finally:
        handle.close()