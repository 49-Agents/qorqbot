from __future__ import annotations

import errno
import os
import stat
import sys

from .errors import UnsupportedSystem


def _file_identity(result: os.stat_result) -> tuple:
    if sys.platform == "darwin":
        # /dev/fd/N can report another st_dev than fstat() does for the same file.
        return (result.st_ino, stat.S_IFMT(result.st_mode), result.st_size,
                result.st_mtime_ns, result.st_birthtime)
    return result.st_dev, result.st_ino


def immutable_database_uri(descriptor: int) -> str:
    held = os.fstat(descriptor)
    if not stat.S_ISREG(held.st_mode):
        raise OSError(errno.EINVAL, "Immutable database descriptor is not a regular file")
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        raise OSError(errno.ENOTSUP, "This host lacks a qualified retained-file descriptor path")
    path = ("/dev/fd/%d" if sys.platform == "darwin" else "/proc/self/fd/%d") % descriptor
    if _file_identity(os.stat(path)) != _file_identity(held):
        raise OSError(errno.ESTALE, "Database descriptor path identifies a different file")
    return f"file:{path}?mode=ro&immutable=1"


def require_descriptor_socket_paths() -> None:
    if not sys.platform.startswith("linux"):
        raise UnsupportedSystem("Encrypted recovery administration is not yet supported on this operating system")
