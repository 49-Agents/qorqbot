"""Descriptor-relative archive files; a symlink is never followed, ancestors included."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import PurePath
import stat
import time
from uuid import uuid4

from qorqut_system import locks, private_files

from ._types import CaptureError

FILE_READ = os.O_RDONLY | private_files.nonblocking_file_flag()
TEMP_PREFIX = ".tmp-"
SPECIAL = (errno.ELOOP, errno.ENXIO, errno.EISDIR)
SOURCE_SPECIAL = "the transcript source is a symlink or special file"


class UnsafePath(Exception):
    pass


@contextmanager
def _refusing(message, codes=SPECIAL):
    try:
        yield
    except OSError as error:
        if error.errno in codes:
            raise UnsafePath(message) from error
        raise


def open_dir(parent, name, create=False):
    with _refusing(f"{name!r} is a symlink or not a directory", (errno.ELOOP, errno.ENOTDIR)):
        return private_files.open_child_folder(parent, name, create=create)


def open_directory_chain(path, create_last=False):
    """Only the final component may be created."""
    pure = PurePath(path)
    folder = private_files.open_folder(pure.parts[0] if pure.is_absolute() else "/")
    try:
        for index, part in enumerate(pure.parts[1:], 2):
            child = open_dir(folder, part, create_last and index == len(pure.parts))
            folder.close()
            folder = child
        return folder
    except BaseException:
        folder.close()
        raise


def _regular(fd, name):
    """Closes ``fd`` when it refuses it."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise UnsafePath(f"{name!r} is not a regular file")
    return info


def open_regular(folder, name, flags=FILE_READ):
    with _refusing(f"{name!r} is a symlink or special file"):
        fd = private_files.open_entry(folder, name, flags, mode=0o600)
    _regular(fd, name)
    return fd


@contextmanager
def opened(folder, name):
    fd = open_regular(folder, name)
    try:
        yield fd
    finally:
        os.close(fd)


def read_small(folder, name, limit):
    try:
        with opened(folder, name) as fd:
            if os.fstat(fd).st_size > limit:
                raise UnsafePath(f"{name!r} is larger than its bound")
            return pread_full(fd, limit + 1, 0)
    except FileNotFoundError:
        return None


def file_size(folder, name):
    try:
        with opened(folder, name) as fd:
            return os.fstat(fd).st_size
    except FileNotFoundError:
        return 0


def pread_full(fd: int, size: int, offset: int) -> bytes:
    """Short only at end of file."""
    chunks = []
    while size > 0 and (data := private_files.read_at(fd, size, offset)):
        chunks.append(data)
        offset += len(data)
        size -= len(data)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def pwrite_full(fd, data, offset):
    view = memoryview(data)
    while view:
        written = private_files.write_at(fd, view, offset)
        view, offset = view[written:], offset + written


def unlink_quietly(folder, name):
    private_files.remove_entry(folder, name, missing_ok=True)


def remove_files(folder, prefix=""):
    for name in private_files.list_entries(folder):
        if name.startswith(prefix):
            unlink_quietly(folder, name)


def stage_temporary(folder, content):
    name = TEMP_PREFIX + uuid4().hex
    fd = private_files.open_entry(folder, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
    try:
        try:
            pwrite_full(fd, content, 0)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        unlink_quietly(folder, name)
        raise
    return name


def publish_immutable(source, temporary, target, name):
    """Fails when ``name`` exists; the temporary is removed either way."""
    try:
        private_files.link_entry(source, temporary, name, target_folder=target)
    finally:
        unlink_quietly(source, temporary)
    private_files.sync_folder(target)


def replace_atomic(folder, temporary, name):
    private_files.rename_entry(folder, temporary, name)
    private_files.sync_folder(folder)


@contextmanager
def exclusive_lock(folder, name, timeout):
    with _refusing(f"{name!r} is a symlink or special file"):
        handle = locks.open_lock(folder, name, create=True)
    try:
        if not stat.S_ISREG(os.fstat(handle.descriptor).st_mode):
            raise UnsafePath(f"{name!r} is not a regular file")
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.acquire(exclusive=True, wait=False)
                break
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    raise CaptureError("archive_busy", "Another capture holds this archive", retryable=True) from None
                time.sleep(0.005)
        yield
    finally:
        handle.close()


class Source:
    """A transcript source; its parent stays open so that the name can be checked again after reading."""

    def __init__(self, path):
        pure = PurePath(path)
        self.name = pure.name
        self.parent = open_directory_chain(str(pure.parent))
        try:
            info = private_files.stat_entry(self.parent, self.name)
            if not stat.S_ISREG(info.st_mode):
                raise UnsafePath(SOURCE_SPECIAL)
            with _refusing(SOURCE_SPECIAL, (errno.ELOOP, errno.ENXIO)):
                self.fd = private_files.open_entry(self.parent, self.name, FILE_READ)
            current = _regular(self.fd, self.name)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                os.close(self.fd)
                raise UnsafePath("the transcript source changed while it was opened")
        except BaseException:
            self.parent.close()
            raise

    def stat(self):
        return os.fstat(self.fd)

    def path_identity(self):
        try:
            info = private_files.stat_entry(self.parent, self.name)
        except FileNotFoundError:
            return None
        return (info.st_dev, info.st_ino) if stat.S_ISREG(info.st_mode) else None

    def close(self):
        os.close(self.fd)
        self.parent.close()
