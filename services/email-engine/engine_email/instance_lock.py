import os

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def _lock_first_byte(handle, mode):
    # msvcrt locks from the current position.
    os.lseek(handle, 0, os.SEEK_SET)
    msvcrt.locking(handle, mode, 1)


def acquire(path):
    """An open descriptor that holds the exclusive lock; OSError when another process has it."""
    handle = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            _lock_first_byte(handle, msvcrt.LK_NBLCK)
        else:
            raise OSError("This platform has no file locking")
    except BaseException:
        os.close(handle)
        raise
    return handle


def release(handle):
    try:
        if fcntl is None and msvcrt is not None:
            _lock_first_byte(handle, msvcrt.LK_UNLCK)
    except OSError:
        pass
    finally:
        os.close(handle)
