"""Reads of one regular file below a root; no symlink below the root is followed."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import os
import stat

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import moved_files
from qorqut_system import private_files

CHUNK = 64 * 1024
_FOLDER = object()  # the ``flags`` of ``_open`` for a folder
_FILE = private_files.read_only_flags()
_DENIED = (errno.EACCES, errno.EPERM)


def missing():
    return DomainError("not_found", "No file exists at this path (it may have been moved, renamed or deleted)")


def symlink():
    return DomainError("symlink_not_followed",
                       "This path passes through a symbolic link; the viewer never follows symbolic links")


def not_regular(kind="not a regular file"):
    return DomainError("not_a_regular_file", f"This path is {kind}; only regular files can be viewed")


def unreadable():
    return DomainError("file_unreadable", "The file exists but the service cannot read it")


def _require_regular(mode):
    if stat.S_ISREG(mode):
        return
    if stat.S_ISDIR(mode):
        raise not_regular("a directory")
    special = any(test(mode) for test in (stat.S_ISCHR, stat.S_ISBLK, stat.S_ISFIFO, stat.S_ISSOCK))
    raise not_regular("a device, pipe or socket" if special else "not a regular file")


def _lstat(parent, name):
    try:
        return private_files.stat_folder(name) if parent is None else private_files.stat_entry(parent, name)
    except (FileNotFoundError, NotADirectoryError):
        raise missing() from None
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise missing() from None
        if exc.errno in _DENIED:
            raise unreadable() from None
        raise


def _open(parent, name, flags):
    try:
        if flags is not _FOLDER:
            return private_files.open_entry(parent, name, flags)
        if parent is None:
            return private_files.open_folder(name)
        return private_files.open_child_folder(parent, name)
    except OSError as exc:
        if exc.errno in _DENIED:
            raise unreadable() from None
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):  # a symlink, or a file where a folder is needed
            if stat.S_ISLNK(_lstat(parent, name).st_mode):
                raise symlink() from None
            raise missing() from None
        if exc.errno in (errno.ENOENT, errno.ENAMETOOLONG):
            raise missing() from None
        raise


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _descend(folder, names):
    """Closes ``folder`` unless it is the result."""
    try:
        for name in names:
            child = _open(folder, name, _FOLDER)
            folder.close()
            folder = child
    except BaseException:
        folder.close()
        raise
    return folder


@contextmanager
def open_directory(root, relative):
    folder = _descend(_open(None, root, _FOLDER), relative.split("/") if relative else ())
    try:
        yield folder
    finally:
        folder.close()


class OpenedFile:
    def __init__(self, stream, relative, info):
        self.stream, self.relative = stream, relative
        self.name = relative.rsplit("/", 1)[-1]
        self.size, self.modified_at = info.st_size, iso(info.st_mtime)
        self.mode = stat.S_IMODE(info.st_mode)

    def read_preview(self, limit):
        """(first ``limit`` bytes, whether there are more)."""
        self.stream.seek(0)
        data = self.stream.read(limit + 1)
        return data[:limit], len(data) > limit

    def sha256(self, limit):
        """None when the file is over ``limit``."""
        if self.size > limit:
            return None
        self.stream.seek(0)
        digest, left = hashlib.sha256(), limit + 1
        # In pieces, since ``limit`` may be far more than memory holds.
        while left > 0 and (chunk := self.stream.read(min(CHUNK, left))):
            digest.update(chunk)
            left -= len(chunk)
        return digest.hexdigest() if left > 0 else None

    def chunks_range(self, start, length):
        """Closes the file when done."""
        try:
            self.stream.seek(start)
            while length > 0 and (chunk := self.stream.read(min(CHUNK, length))):
                length -= len(chunk)
                yield chunk
        finally:
            self.close()

    def chunks(self):
        return self.chunks_range(0, self.size)

    def close(self):
        self.stream.close()


def open_regular(root, relative, *, redirect=True):
    try:
        return _open_regular(root, relative)
    except DomainError as error:
        if error.code != "not_found" or not redirect:
            raise
        target = moved_files.destination(root, relative)
        if target is None:
            raise
        return _open_regular(root, target)


def _open_regular(root, relative):
    *folders, name = relative.split("/")
    parent = _descend(private_files.open_folder(root, follow_link=True), folders)
    try:
        mode = _lstat(parent, name).st_mode  # checked before opening, so a device or FIFO is never opened
        if stat.S_ISLNK(mode):
            raise symlink()
        _require_regular(mode)
        descriptor = _open(parent, name, _FILE)
    finally:
        parent.close()
    try:
        info = os.fstat(descriptor)
        _require_regular(info.st_mode)
    except BaseException:
        os.close(descriptor)
        raise
    return OpenedFile(os.fdopen(descriptor, "rb"), relative, info)
