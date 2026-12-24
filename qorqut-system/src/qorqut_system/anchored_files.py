"""Read a regular file by walking from / through the held descriptor of each parent.

The components come from the caller's validated root and relative path. This operation
requires a no-follow walk even through the root itself. It never reopens a path by name.
"""
from __future__ import annotations

from collections.abc import Sequence
import errno
import os
import stat
from typing import BinaryIO

from .errors import UnexpectedFileType, UnsupportedSystem


_DIRECTORY_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")
_UNSUPPORTED = "This system cannot open a file relative to each parent without following links"


def _directory_stat_supported() -> bool:
    """Whether a directory can be opened by path and an entry inspected relative to it without following links."""
    return (os.name == "posix" and getattr(os, "O_RDONLY", None) is not None
            and all(getattr(os, flag, None) for flag in _DIRECTORY_FLAGS)
            and all(callable(getattr(os, fn, None)) for fn in ("open", "stat", "fstat", "close"))
            and os.stat in getattr(os, "supports_dir_fd", ())
            and os.stat in getattr(os, "supports_follow_symlinks", ()))


def private_entry_supported() -> bool:
    """Whether the directory and entry can be checked against the effective user without opening the entry."""
    return _directory_stat_supported() and callable(getattr(os, "geteuid", None))


def supported() -> bool:
    """Whether all operations needed by the walk are available on this system."""
    return (_directory_stat_supported() and os.open in getattr(os, "supports_dir_fd", ())
            and all(getattr(os, flag, None) for flag in ("O_NONBLOCK", "O_NOCTTY"))
            and callable(getattr(os, "fdopen", None)))


def require_supported() -> None:
    """Check the whole operation before opening the root or committing to a later read."""
    if not supported():
        raise UnsupportedSystem(_UNSUPPORTED)


def _open_component(parent: int, name: str, flags: int) -> int:
    try:
        return os.open(name, flags, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in {errno.ELOOP, errno.ENOTDIR}:
            raise
        # Some systems report a link as a non-directory when a directory was requested.
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise UnexpectedFileType(mode) from None
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)) from None


def open_regular(components: Sequence[str]) -> tuple[BinaryIO, os.stat_result]:
    """Open single path components below / and return the caller-owned binary stream and its stat.

    A parent stays open until its child is held. Check the final entry before opening a possible
    device or pipe, then check the descriptor again in case the name changed between calls.
    """
    require_supported()
    names = tuple(components)
    if (isinstance(components, str) or not names
            or any(not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name
                   for name in names)):
        raise ValueError("Expected individual path components")

    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
    descriptor = None
    try:
        parent = os.open("/", directory)
        try:
            for name in names[:-1]:
                child = _open_component(parent, name, directory | os.O_NOFOLLOW)
                previous, parent = parent, child
                os.close(previous)
            mode = os.stat(names[-1], dir_fd=parent, follow_symlinks=False).st_mode
            if not stat.S_ISREG(mode):
                raise UnexpectedFileType(mode)
            descriptor = _open_component(parent, names[-1], file_flags)
        finally:
            os.close(parent)

        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise UnexpectedFileType(info.st_mode)
        stream = os.fdopen(descriptor, "rb")
        descriptor = None
        return stream, info
    except NotImplementedError as exc:
        raise UnsupportedSystem(_UNSUPPORTED) from exc
    except OSError as exc:
        # A runtime or filesystem may reject a primitive advertised by the interpreter.
        if exc.errno in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise UnsupportedSystem(_UNSUPPORTED) from exc
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
