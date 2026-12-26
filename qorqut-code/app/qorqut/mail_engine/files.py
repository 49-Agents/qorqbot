from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import stat
import uuid

from qorqut_operations.contracts import DomainError

DIRECTORY_MODE, FILE_MODE = 0o700, 0o600
# Owner and mode are checked only where the system has them (not Windows).
_POSIX = hasattr(os, "geteuid")
_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


def _refuse(message):
    return DomainError("invalid_configuration", message)


def _exposed(info):
    return _POSIX and (info.st_uid != os.geteuid() or info.st_mode & 0o077)


def encoded(value) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def private_directory(path) -> Path:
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
    if not stat.S_ISDIR(info.st_mode):
        raise _refuse("A private directory must be a real directory")
    if _exposed(info):
        raise _refuse("A private directory must belong to the service user with mode 0700")
    return path


def read_private(path, *, max_bytes=65536) -> bytes | None:
    """None only when the file does not exist."""
    try:
        descriptor = os.open(Path(path), os.O_RDONLY | _OPEN_FLAGS)
    except FileNotFoundError:
        return None
    except OSError:
        raise _refuse("A private file cannot be opened") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise _refuse("A private file must be a regular file")
        if _exposed(info):
            raise _refuse("A private file must belong to the service user with mode 0600")
        if info.st_size > max_bytes:
            raise _refuse("A private file is larger than its bound")
        return os.read(descriptor, max_bytes)
    finally:
        os.close(descriptor)


def write_private(directory, name, data: bytes) -> None:
    directory = Path(directory)
    if not name or name.startswith(".") or os.sep in name:
        raise _refuse("A private file name is one plain name")
    temporary = directory / f".{name}.{uuid.uuid4().hex}"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS, FILE_MODE)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, directory / name)
        _sync_directory(directory)
    except OSError:
        raise _refuse("A private file cannot be written") from None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _sync_directory(directory):
    """Makes the rename durable; skipped on Windows, which cannot open a directory."""
    if only_directory := getattr(os, "O_DIRECTORY", 0):
        with contextlib.suppress(OSError):
            descriptor = os.open(directory, os.O_RDONLY | only_directory | getattr(os, "O_CLOEXEC", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def remove_private(directory, name) -> None:
    try:
        os.unlink(Path(directory) / name)
    except FileNotFoundError:
        pass
    except OSError:
        raise _refuse("A private file cannot be removed") from None
