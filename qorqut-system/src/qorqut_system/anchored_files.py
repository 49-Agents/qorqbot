from __future__ import annotations

from collections.abc import Sequence
import errno
import os
import stat
from typing import BinaryIO

from .errors import UnexpectedFileType, UnsupportedSystem

_UNSUPPORTED = "This system cannot open a file relative to each parent without following links"


def _has(functions, flags=()):
    return (all(callable(getattr(os, name, None)) for name in functions)
            and all(getattr(os, name, None) for name in flags))


def _walk_supported():
    return (os.name == "posix" and getattr(os, "O_RDONLY", None) is not None
            and _has(("open", "stat", "fstat", "close"), ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"))
            and all(os.stat in getattr(os, name, ()) for name in ("supports_dir_fd", "supports_follow_symlinks")))


def private_entry_supported() -> bool:
    return _walk_supported() and _has(["geteuid"])


def supported() -> bool:
    return (_walk_supported() and os.open in getattr(os, "supports_dir_fd", ())
            and _has(["fdopen"], ("O_NONBLOCK", "O_NOCTTY")))


def require_supported() -> None:
    if not supported():
        raise UnsupportedSystem(_UNSUPPORTED)


def _require_regular(mode):
    if not stat.S_ISREG(mode):
        raise UnexpectedFileType(mode)


def _open_below(parent, name, flags):
    try:
        return os.open(name, flags, dir_fd=parent)
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        # Some systems answer ENOTDIR for a link where a folder was asked for.
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise UnexpectedFileType(mode) from None
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)) from None


def open_regular(components: Sequence[str]) -> tuple[BinaryIO, os.stat_result]:
    """Open the file at these single names below ``/``; the caller closes the stream."""
    require_supported()
    names = tuple(components)
    if isinstance(components, str) or not names or any(
            not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name for name in names):
        raise ValueError("Expected individual path components")
    *parents, last = names
    folder = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    held = []
    try:
        held.append(os.open("/", folder))
        for name in parents:
            held.append(_open_below(held[0], name, folder | os.O_NOFOLLOW))
            os.close(held.pop(0))
        # Checked before the open too, which could act on a device or a pipe.
        _require_regular(os.stat(last, dir_fd=held[0], follow_symlinks=False).st_mode)
        held.append(_open_below(held[0], last, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC))
        os.close(held.pop(0))
        info = os.fstat(held[0])
        _require_regular(info.st_mode)
        stream = os.fdopen(held[0], "rb")
        held.clear()
        return stream, info
    except (NotImplementedError, OSError) as error:
        if isinstance(error, OSError) and error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        raise UnsupportedSystem(_UNSUPPORTED) from error
    finally:
        for descriptor in held:
            os.close(descriptor)
