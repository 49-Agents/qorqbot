from contextlib import closing, contextmanager
import fcntl
import os
from pathlib import Path
import stat

from .errors import PrivateFileError


def _flock(descriptor, exclusive, wait):
    fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (0 if wait else fcntl.LOCK_NB))


def _at(target, name):
    """A path and its ``dir_fd``. No folder at all is refused, since ``dir_fd=None`` means the current one."""
    if isinstance(target, int):
        return name, target
    descriptor = getattr(target, "descriptor", None)
    return (Path(target) / name, None) if descriptor is None else (name, descriptor)


def _open(target, name, flags, mode=0o600):
    path, parent = _at(target, name)
    return os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW, mode, dir_fd=parent)


class LockFile:
    def __init__(self, descriptor, identity, target, name):
        self.descriptor, self.identity = descriptor, identity
        self._place = target, name

    def acquire(self, *, exclusive=True, wait=True):
        _flock(self.descriptor, exclusive, wait)

    def verify(self):
        path, parent = _at(*self._place)
        info = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != self.identity:
            raise PrivateFileError("The lock file changed")

    def release(self):
        fcntl.flock(self.descriptor, fcntl.LOCK_UN)

    def close(self):
        os.close(self.descriptor)


def open_descriptor(target, name, *, write=True):
    return _open(target, name, os.O_RDWR if write else os.O_RDONLY)


def open_lock(target, name, *, create=True, write=True, mode=0o600, regular=False, verify=False, nonblock=False):
    flags = ((os.O_RDWR if write else os.O_RDONLY) | (os.O_CREAT if create else 0)
             | (os.O_NONBLOCK if nonblock else 0))
    descriptor = _open(target, name, flags, mode)
    try:
        info = os.fstat(descriptor)
        if regular and not stat.S_ISREG(info.st_mode):
            raise PrivateFileError("A lock file must be a regular file")
        opened = LockFile(descriptor, (info.st_dev, info.st_ino), target, name)
        if verify:
            opened.verify()
        return opened
    except BaseException:
        os.close(descriptor)
        raise


def acquire(stream, *, exclusive=True, wait=True):
    _flock(stream.fileno(), exclusive, wait)


def release(stream):
    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def held(stream, *, exclusive=True, wait=True):
    acquire(stream, exclusive=exclusive, wait=wait)
    try:
        yield
    finally:
        release(stream)


@contextmanager
def lock(directory, name, *, exclusive=True, wait=True, create=True, mode=0o600):
    with closing(open_lock(directory, name, create=create, write=exclusive or create, mode=mode)) as opened:
        opened.acquire(exclusive=exclusive, wait=wait)
        try:
            yield opened
        finally:
            opened.release()
