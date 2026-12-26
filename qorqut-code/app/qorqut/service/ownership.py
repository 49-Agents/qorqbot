from contextlib import closing
import os
import stat
import threading

from qorqut.instance_paths import InstancePathError, InstancePaths
from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError

LOCK_NAME = "instance-lifetime.lock"


def _file_id(info):
    return info.st_dev, info.st_ino


def _unavailable(reason):
    return DomainError("ownership_unavailable", f"Instance ownership cannot be taken: {reason}")


def _lost(reason):
    return DomainError("ownership_lost", reason)


def _claim(handle):
    info = private_files.stat_folder(handle.descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not private_files.is_mine(info):
        raise _unavailable("the lock file is not a plain file owned by this user")
    if not private_files.is_owner_only_writable(info):
        raise _unavailable("the lock file is writable by other users")
    try:
        handle.acquire(exclusive=True, wait=False)
    except BlockingIOError:
        raise DomainError("instance_in_use", "Another backend already owns this instance") from None
    try:
        handle.verify()
    except PrivateFileError:
        raise _unavailable("the lock file was replaced while it was being locked") from None
    os.ftruncate(handle.descriptor, 0)
    os.write(handle.descriptor, f"{os.getpid()}\n".encode())
    return _file_id(info)


class InstanceOwnership:
    """The lock ends with the process. Its file is never removed: a new one would admit a second owner."""

    def __init__(self, paths: InstancePaths):
        if not isinstance(paths, InstancePaths):
            raise DomainError("invalid_configuration", "Instance ownership requires the explicit instance paths")
        self._paths, self._guard = paths, threading.RLock()
        self._lock = self._identity = None

    @property
    def held(self) -> bool:
        return self._lock is not None

    @property
    def identity(self):
        """``(device, inode)`` of the held lock file."""
        return self._identity

    @property
    def path(self):
        return self._paths.runtime / LOCK_NAME

    def acquire(self) -> "InstanceOwnership":
        with self._guard:
            if self.held:
                self.verify()
                return self
            try:
                directory = self._paths.runtime
                folder = private_files.open_folder(directory)
            except InstancePathError as error:
                raise _unavailable("the instance runtime location crosses a symlink") from error
            except OSError as error:
                raise _unavailable("the instance runtime directory is missing or is not a plain directory") from error
            with closing(folder):
                if _file_id(os.stat(directory, follow_symlinks=False)) != _file_id(private_files.stat_folder(folder)):
                    raise _unavailable("the instance runtime directory was replaced")
                try:
                    handle = locks.open_lock(folder, LOCK_NAME)
                except OSError as error:
                    raise _unavailable("the lock file is a symlink or cannot be opened") from error
                try:
                    self._identity = _claim(handle)
                except BaseException:
                    handle.close()
                    raise
            self._lock = handle
            return self

    def verify(self) -> None:
        with self._guard:
            if not self.held:
                raise _lost("This backend does not own the instance")
            try:
                current = _file_id(os.stat(self.path, follow_symlinks=False))
            except (OSError, InstancePathError):
                raise _lost("The instance lifetime lock file is gone or unsafe") from None
            if current != self._identity:
                raise _lost("The instance lifetime lock file was replaced")

    def release(self) -> None:
        with self._guard:
            handle, self._lock, self._identity = self._lock, None, None
            if handle is not None:
                handle.close()
