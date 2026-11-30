"""The few private files of the mail engine: its endpoint and the arrival cursors, on Linux, Mac and Windows.

The host's own private-file helpers (``qorqut.private_files``) use ``os.geteuid`` and directory descriptors, which Windows
does not have, so these small ones check owner and mode only where the system has them. A file is written beside its name and
renamed over it, so a reader sees the old file or the new one and never half of one. Nothing here logs; an error names no
path and no value.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat
import uuid

from qorqut_operations.contracts import DomainError

DIRECTORY_MODE, FILE_MODE = 0o700, 0o600
_POSIX = hasattr(os, "geteuid")


def _refuse(message):
    return DomainError("invalid_configuration", message)


def private_directory(path) -> Path:
    """``path`` as a real directory only this user can use, made when missing (each missing level on the way too)."""
    path = Path(path)
    if not path.is_absolute():
        raise _refuse("A private directory must be an absolute path")
    if not os.path.lexists(path):
        if not os.path.lexists(path.parent):
            private_directory(path.parent)
        try:
            path.mkdir(mode=DIRECTORY_MODE)
            os.chmod(path, DIRECTORY_MODE)
        except FileExistsError:
            pass
        except OSError:
            raise _refuse("A private directory cannot be made") from None
    try:
        info = os.lstat(path)
    except OSError:
        raise _refuse("A private directory is missing") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise _refuse("A private directory must be a real directory")
    if _POSIX and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise _refuse("A private directory must belong to the service user with mode 0700")
    return path


def read_private(path, *, max_bytes=65536) -> bytes | None:
    """The bytes of a private file, or None when it does not exist. A symlink, a file of another user or a file others can
    read is refused, as is one larger than ``max_bytes``."""
    path = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise _refuse("A private file cannot be opened") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise _refuse("A private file must be a regular file")
        if _POSIX and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise _refuse("A private file must belong to the service user with mode 0600")
        if info.st_size > max_bytes:
            raise _refuse("A private file is larger than its bound")
        return os.read(descriptor, max_bytes + 1)[:max_bytes]
    finally:
        os.close(descriptor)


def write_private(directory, name, data: bytes) -> None:
    """Replace ``directory/name`` with ``data`` atomically, as a 0600 file."""
    directory = Path(directory)
    if os.sep in name or name in {"", ".", ".."} or name.startswith("."):
        raise _refuse("A private file name is one plain name")
    temporary = directory / f".{name}.{uuid.uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(temporary, flags, FILE_MODE)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view):]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, directory / name)
        _sync_directory(directory)
    except OSError:
        raise _refuse("A private file cannot be written") from None
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def remove_private(directory, name) -> None:
    """Remove ``directory/name``; nothing happens when it is absent."""
    try:
        os.unlink(Path(directory) / name)
    except FileNotFoundError:
        pass
    except OSError:
        raise _refuse("A private file cannot be removed") from None


def _sync_directory(directory) -> None:
    """Make the rename durable where the system lets a directory be opened (not Windows)."""
    flags = getattr(os, "O_DIRECTORY", None)
    if flags is None:
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY | flags | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
