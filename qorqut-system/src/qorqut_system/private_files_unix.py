"""Every ``folder`` is a ``Folder``, an open descriptor or a path; no final link is followed unless a name says so."""
from contextlib import contextmanager, suppress
from itertools import takewhile
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys
import tempfile

from .errors import PrivateFileError, UnsupportedSystem

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600
RENAME_NOREPLACE = 1            # renameat2 on Linux
RENAME_EXCL = 0x00000004        # renameatx_np on macOS


def _refuse(message):
    return PrivateFileError(message)


class Folder:
    def __init__(self, descriptor):
        self.descriptor = descriptor

    def close(self):
        os.close(self.descriptor)


def _descriptor(folder):
    """Anything but a ``Folder`` is returned as it is, also another object that has a descriptor."""
    return folder.descriptor if isinstance(folder, Folder) else folder


def _is_path(folder):
    return isinstance(folder, (str, os.PathLike))


def _at(folder, name):
    """A path and its ``dir_fd``."""
    return (Path(folder) / name, None) if _is_path(folder) else (name, _descriptor(folder))


def duplicate_folder(folder):
    return Folder(os.dup(_descriptor(folder)))


def open_folder(folder, name=None, *, create=False, mode=DIRECTORY_MODE, follow_link=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | (0 if follow_link else os.O_NOFOLLOW)
    path, parent = (Path(folder), None) if name is None else _at(folder, name)
    if create and parent is None:
        # Not make_folder_path: without a folder this is the bare name, which must fail and not be made in the cwd.
        path.mkdir(mode=mode, parents=True, exist_ok=True)
    return Folder(os.open(path, flags, dir_fd=parent))


def stat_folder(folder):
    return os.stat(folder, follow_symlinks=False) if _is_path(folder) else os.fstat(_descriptor(folder))


def list_entries(folder):
    return os.listdir(_descriptor(folder))


def scan_folder(folder):
    return os.scandir(_descriptor(folder))


def walk_entries(folder):
    with scan_folder(folder) as entries:
        for entry in entries:
            yield entry.name


def changed_at(target, name=None):
    return (stat_folder(target) if name is None else stat_entry(target, name)).st_ctime_ns


def stat_entry(folder, name):
    path, parent = _at(folder, name)
    return os.stat(path, dir_fd=parent, follow_symlinks=False)


def open_entry(folder, name, flags, *, mode=FILE_MODE):
    path, parent = _at(folder, name)
    return os.open(path, flags | os.O_NOFOLLOW, mode, dir_fd=parent)


def open_read(folder, name, *, nonblock=False):
    return open_entry(folder, name, os.O_RDONLY | (getattr(os, "O_NONBLOCK", 0) if nonblock else 0))


def nonblocking_file_flag():
    return os.O_NONBLOCK


def close_on_exec_flag():
    return os.O_CLOEXEC


def read_only_flags():
    return os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


def read_at(descriptor, size, offset):
    return os.pread(descriptor, size, offset)


def write_at(descriptor, data, offset):
    return os.pwrite(descriptor, data, offset)


def _new_file_flags():
    # Read at the call: this module is imported on Windows too, where os has no O_NOFOLLOW.
    return os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def create_file(folder, name, *, mode=FILE_MODE):
    return open_entry(folder, name, _new_file_flags(), mode=mode)


def _fill(descriptor, data, sync, mode=None):
    """Closes the descriptor, also on a failure."""
    try:
        if mode is not None:
            os.fchmod(descriptor, mode)
        stream = os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        stream.write(data)
        if sync:
            stream.flush()
            os.fsync(stream.fileno())


def create_entry(folder, name, data, *, mode=FILE_MODE, sync=True):
    _fill(create_file(folder, name, mode=mode), data, sync)


def replace_entry(folder, name, data, *, mode=FILE_MODE, sync=True, prefix=None, suffix="", token_bytes=8,
                  chmod=True):
    path, parent = _at(folder, name)
    temporary = (prefix or "." + name + ".") + secrets.token_hex(token_bytes) + suffix
    if parent is None:
        temporary = path.parent / temporary
    try:
        _fill(os.open(temporary, _new_file_flags(), mode, dir_fd=parent), data, sync, mode if chmod else None)
        os.replace(temporary, path, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=parent)


def ensure_entry(folder, name, *, mode=FILE_MODE):
    os.close(open_entry(folder, name, os.O_RDWR | os.O_CREAT, mode=mode))


def append_entry(folder, name, data, *, mode=FILE_MODE):
    descriptor = open_entry(folder, name, os.O_WRONLY | os.O_APPEND | os.O_CREAT, mode=mode)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)


def _remove(operation, folder, name, missing_ok):
    path, parent = _at(folder, name)
    try:
        operation(path, dir_fd=parent)
    except FileNotFoundError:
        if not missing_ok:
            raise


def remove_entry(folder, name, *, missing_ok=False):
    _remove(os.unlink, folder, name, missing_ok)


def remove_folder(folder, name, *, missing_ok=False):
    _remove(os.rmdir, folder, name, missing_ok)


def remove_tree(folder, name, *, ignore_errors=False):
    path, parent = _at(folder, name)
    shutil.rmtree(path, ignore_errors=ignore_errors, dir_fd=parent)


def fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_folder(folder):
    if _is_path(folder):
        fsync_directory(folder)
    else:
        os.fsync(_descriptor(folder))


def sync_tree(path):
    os.sync()


def is_mine(info):
    return info.st_uid == os.geteuid()


def is_private(info):
    return not info.st_mode & 0o077


def is_private_and_mine(info):
    return is_private(info) and is_mine(info)


def is_owner_only_writable(info):
    return is_mine(info) and not info.st_mode & 0o022


def ownership_of(info):
    return info.st_uid, info.st_gid


def owner_of(info):
    return info.st_uid


def mode_of(info, *, mask=0o777):
    return stat.S_IMODE(info.st_mode) & mask


def is_executable(target, name=None):
    if name is None and not _is_path(target):
        info = os.fstat(_descriptor(target))
    else:
        path, parent = (target, None) if name is None else _at(target, name)
        info = os.stat(path, dir_fd=parent)
    return bool(info.st_mode & stat.S_IXUSR)


def set_private(target, *, mode=FILE_MODE):
    if isinstance(target, bytes) or _is_path(target):
        os.chmod(target, mode)
    else:
        os.fchmod(_descriptor(target), mode)


def reopen_folder(path):
    """Give the owner of a closed folder all rights on it again, and nobody else any, so that it can be moved, emptied or
    removed. A link is followed, so the caller looks first."""
    os.chmod(path, DIRECTORY_MODE)


def clear_read_only(path):
    """Give the owner back the right to write ``path``, for a removal that was refused and is tried again.

    The owner's write bit is the only one left. A link is followed, as ``os.chmod`` follows it."""
    os.chmod(path, stat.S_IWRITE)


@contextmanager
def private_umask(mode=0o077):
    previous = os.umask(mode)
    try:
        yield
    finally:
        os.umask(previous)


def user_key():
    return str(os.getuid())


def read_link(folder, name=None):
    path, parent = (folder, None) if name is None else _at(folder, name)
    return os.readlink(path, dir_fd=parent)


def make_link(target, link, *, target_is_directory=False, folder=None):
    os.symlink(target, link, target_is_directory=target_is_directory, dir_fd=_descriptor(folder))


def replace_link(target, link):
    link = Path(link)
    temporary = link.with_name(f".{link.name}.{secrets.token_hex(8)}")
    with suppress(FileNotFoundError):
        os.unlink(temporary)
    make_link(target, temporary)
    try:
        os.replace(temporary, link)
    except OSError:
        os.unlink(temporary)
        raise


def make_folder(folder, name, *, mode=DIRECTORY_MODE):
    path, parent = _at(folder, name)
    os.mkdir(path, mode, dir_fd=parent)


def make_folder_path(path, *, mode=DIRECTORY_MODE, parents=False):
    Path(path).mkdir(mode=mode, parents=parents, exist_ok=True)


def make_private_directory(path, *, mode=DIRECTORY_MODE, parents=False):
    path = Path(path)
    make_folder_path(path, mode=mode, parents=parents)
    os.chmod(path, mode)
    return path


def make_private_folders(path):
    path = Path(path)
    missing = [*takewhile(lambda folder: not folder.is_dir(), (path, *path.parents))]
    for folder in reversed(missing):
        try:
            os.mkdir(folder, DIRECTORY_MODE)
        except FileExistsError:
            if not folder.is_dir():
                raise
        else:
            os.chmod(folder, DIRECTORY_MODE)  # the umask may take the owner's own rights


def open_child_folder(folder, name, *, create=False, mode=DIRECTORY_MODE, sync=True):
    if create:
        try:
            make_folder(folder, name, mode=mode)
        except FileExistsError:
            create = False
    child = Folder(open_entry(folder, name, os.O_RDONLY | os.O_DIRECTORY))
    if create and sync:
        sync_folder(folder)
    return child


def require_private_directory(path, *, create=False):
    path = Path(path)
    if not path.is_absolute():
        raise _refuse("Private directories must be absolute paths")
    if create and not os.path.lexists(path):
        path.mkdir(mode=DIRECTORY_MODE, parents=True)
        os.chmod(path, DIRECTORY_MODE)
    try:
        info = os.lstat(path)
    except OSError as error:
        raise _refuse("A private directory is missing") from error
    if not stat.S_ISDIR(info.st_mode):
        raise _refuse("A private directory must be a real directory, not a symlink")
    if not is_private_and_mine(info):
        raise _refuse("A private directory must be owned by the service user with mode 0700")
    return path


def read_private_file(path, *, max_bytes=65536, directory_check=True):
    path = Path(path)
    if not path.is_absolute():
        raise _refuse("Private files must be absolute paths")
    if directory_check:
        require_private_directory(path.parent)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0))
    except OSError as error:
        raise _refuse("A private file cannot be opened (missing or a symlink)") from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise _refuse("A private file must be a regular file")
        if not is_private_and_mine(info):
            raise _refuse("A private file must be owned by the service user with mode 0600")
        if info.st_size > max_bytes or len(data := os.read(descriptor, max_bytes + 1)) > max_bytes:
            raise _refuse("A private file is larger than its documented bound")
        return data
    finally:
        os.close(descriptor)


def open_private_file(folder, name, *, append=False):
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    return os.fdopen(open_entry(folder, name, flags), "ab" if append else "wb")


def write_private_file(directory, name, data):
    directory = require_private_directory(directory)
    if os.sep in name or name in ("", ".", ".."):
        raise _refuse("Invalid private file name")
    path = directory / name
    descriptor = os.open(path, _new_file_flags() | os.O_CLOEXEC, FILE_MODE)
    try:
        rest = memoryview(data)
        while rest:
            rest = rest[os.write(descriptor, rest):]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        with suppress(OSError):
            os.unlink(path)
        raise
    os.close(descriptor)
    fsync_directory(directory)
    return path


def rename_entry(folder, source, target):
    path, parent = _at(folder, source)
    os.rename(path, _at(folder, target)[0], src_dir_fd=parent, dst_dir_fd=parent)


def rename_entry_exclusive(folder, source, target, *, target_folder=None):
    target_folder = folder if target_folder is None else target_folder
    if _is_path(folder) or _is_path(target_folder):
        raise UnsupportedSystem("A rename that never replaces needs both folders open")
    import ctypes
    name, flag = ("renameatx_np", RENAME_EXCL) if sys.platform == "darwin" else ("renameat2", RENAME_NOREPLACE)
    rename = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if rename is None:
        raise UnsupportedSystem("This host has no rename that refuses an existing name")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(_descriptor(folder), os.fsencode(source), _descriptor(target_folder), os.fsencode(target), flag):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def link_entry(folder, source, target, *, target_folder=None, follow_symlinks=False):
    target_folder = folder if target_folder is None else target_folder
    if _is_path(folder) and _is_path(target_folder):
        source, target = Path(folder) / source, Path(target_folder) / target
        folder = target_folder = None
    os.link(source, target, src_dir_fd=_descriptor(folder), dst_dir_fd=_descriptor(target_folder),
            follow_symlinks=follow_symlinks)


def make_temporary_file(folder=None, *, prefix=None, suffix=None, text=False):
    return tempfile.mkstemp(suffix, prefix, folder, text)


def make_temporary_folder(folder=None, *, prefix=None, suffix=None):
    return tempfile.mkdtemp(suffix, prefix, folder)


def temporary_folder(folder=None, *, prefix=None, suffix=None, ignore_cleanup_errors=False):
    return tempfile.TemporaryDirectory(suffix, prefix, folder, ignore_cleanup_errors)


def temporary_file(folder=None, *, mode="w+b", buffering=-1, encoding=None, newline=None, prefix=None, suffix=None):
    return tempfile.TemporaryFile(mode, buffering, encoding, newline, suffix, prefix, folder)
