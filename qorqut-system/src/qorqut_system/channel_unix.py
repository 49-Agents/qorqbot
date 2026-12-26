"""Every ``dir_fd`` is a layer folder or an open descriptor; an ``identity`` is ``(device, inode)``."""
from __future__ import annotations

from contextlib import nullcontext, suppress
import errno
import os
from pathlib import Path
import socket
import stat
import struct
import sys

from . import places
from .errors import PathChanged, UnsafePath
from .private_files_unix import private_umask
from .retained import require_descriptor_socket_paths

CHANNEL_MODE = 0o600


def path_fits(path) -> bool:
    """Under macOS's limit of 104 bytes everywhere, so that a path fits on every system."""
    return len(os.fsencode(str(path))) < 104


def new_socket():
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def connect_socket(connection, path, *, timeout=None):
    if timeout is not None:
        connection.settimeout(timeout)
    connection.connect(str(path))


def connect(path, *, timeout=None):
    connection = new_socket()
    try:
        connect_socket(connection, path, timeout=timeout)
    except BaseException:
        connection.close()
        raise
    return connection


def _answers(path):
    # A probe that cannot be created raises: it does not mean that nobody listens.
    with new_socket() as probe:
        try:
            connect_socket(probe, path, timeout=1.0)
        except socket.timeout:
            return True         # a listener with a full queue still holds the path
        except OSError:
            return False
        return True


def _start(listener, backlog, timeout):
    listener.listen(backlog)
    if timeout is not None:
        listener.settimeout(timeout)


def _listen(path, backlog, mode, timeout, mask):
    listener = new_socket()
    try:
        with mask:
            listener.bind(str(path))
        os.chmod(path, mode)
        _start(listener, backlog, timeout)
    except BaseException:
        listener.close()
        raise
    return listener


def listen(path, *, backlog=16, mode=CHANNEL_MODE, timeout=None):
    """Replaces a socket whose listener is gone, and nothing else that is at the path."""
    path = Path(path)
    if not places.channel_path_fits(path):
        raise UnsafePath("The path is too long for a local channel on this system")
    in_use = False
    with suppress(OSError):     # the bind reports what is wrong with the path
        if path.is_socket():
            in_use = _answers(path)
            if not in_use:
                path.unlink()
    if in_use:
        raise OSError(errno.EADDRINUSE, "Another process is listening at this channel path")
    return _listen(path, backlog, mode, timeout, private_umask(0o177))


def listen_here(path, *, backlog=16, mode=CHANNEL_MODE, timeout=None):
    return _listen(path, backlog, mode, timeout, nullcontext())


def _descriptor(folder):
    """A folder object is never unwrapped to None, which ``os`` takes for the current folder."""
    found = getattr(folder, "descriptor", None)
    return folder if found is None else found


def _address_in(dir_fd, name):
    return "/proc/self/fd/%d/%s" % (int(dir_fd), name)


def _entry(dir_fd, name):
    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    return (info.st_dev, info.st_ino), info


def _is_channel(info, mode):
    return stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == mode


def listen_in_directory(dir_fd, name, *, mode=CHANNEL_MODE, backlog=8, timeout=0.2):
    require_descriptor_socket_paths()
    dir_fd = _descriptor(dir_fd)
    listener, identity = new_socket(), None
    try:
        with suppress(FileNotFoundError):
            os.lstat(name, dir_fd=dir_fd)
            raise FileExistsError(errno.EEXIST, "The path already exists", name)
        listener.bind(_address_in(dir_fd, name))
        identity, _ = _entry(dir_fd, name)
        os.chmod(name, mode, dir_fd=dir_fd, follow_symlinks=False)
        secured, info = _entry(dir_fd, name)
        if not _is_channel(info, mode):
            raise UnsafePath("The local channel could not be secured")
        if secured != identity:
            raise PathChanged("The local channel changed while it was being secured")
        _start(listener, backlog, timeout)
    except BaseException:
        listener.close()
        remove_in_directory(dir_fd, name, identity)
        raise
    return listener, identity


def connect_in_directory(dir_fd, name, *, mode=CHANNEL_MODE, timeout=None):
    require_descriptor_socket_paths()
    dir_fd = _descriptor(dir_fd)
    try:
        _, info = _entry(dir_fd, name)
    except FileNotFoundError as error:
        raise UnsafePath("The local channel is not there") from error
    if not _is_channel(info, mode):
        raise UnsafePath("The local channel at that path is not the expected socket")
    return connect(_address_in(dir_fd, name), timeout=timeout)


def remove_in_directory(dir_fd, name, identity):
    dir_fd = _descriptor(dir_fd)
    if identity is None:
        return
    try:
        found, info = _entry(dir_fd, name)
    except FileNotFoundError:
        return
    if found == tuple(identity) and stat.S_ISSOCK(info.st_mode):
        os.unlink(name, dir_fd=dir_fd)


def peer(connection):
    pid = uid = None
    with suppress(OSError, AttributeError, ValueError):
        if sys.platform == "darwin":
            pid = int.from_bytes(connection.getsockopt(0, 0x002, 4)[:4], sys.byteorder, signed=True)
            credential = connection.getsockopt(0, 0x001, 76)    # LOCAL_PEERCRED, a struct xucred: version, uid, ...
            uid = int.from_bytes(credential[4:8], sys.byteorder)
        else:
            pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return pid, uid


def check_caller(connection, *, uid=None, pid=None, read_peer=None) -> bool:
    found_pid, found_uid = (read_peer or peer)(connection)
    return (found_uid is not None and found_uid == (os.geteuid() if uid is None else uid)
            and (pid is None or found_pid == pid))
