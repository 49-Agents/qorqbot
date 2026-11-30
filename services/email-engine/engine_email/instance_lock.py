"""One engine per database file. Uses ``fcntl.flock`` where the platform has it and ``msvcrt.locking`` on Windows.

Importing this module never fails on Windows: ``fcntl`` (Unix only) is looked up once, here, and nowhere else at engine
start. A held lock raises ``OSError`` exactly as the earlier inline ``fcntl.flock`` call did."""

import os

try:
    import fcntl
except ImportError:  # Windows has no fcntl
    fcntl = None
try:
    import msvcrt
except ImportError:  # Unix has no msvcrt
    msvcrt = None


def acquire(path):
    """Open ``path`` and take an exclusive, non-blocking lock on it. Returns the descriptor; raises ``OSError`` if held."""
    handle = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            # Windows byte-range locks start at the current position; always lock the first byte.
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            raise OSError("This platform has no file locking")
    except BaseException:
        os.close(handle)
        raise
    return handle


def release(handle):
    """Give the lock back and close the descriptor. Closing alone releases an ``flock``; Windows is unlocked first."""
    try:
        if fcntl is None and msvcrt is not None:
            try:
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
    finally:
        os.close(handle)
