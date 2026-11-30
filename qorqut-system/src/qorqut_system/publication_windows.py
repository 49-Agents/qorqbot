"""Exclusive publication of a fully written file on Windows.

Managed instruction and layout updates publish each new file only once it is completely written and synced, and only
if its name is still absent; an interrupted publication must never leave a partial file at the destination.

Windows has no unnamed file and no ``renameatx_np``, so -- as on macOS -- the file is written in a private staging
folder on the same volume and published with the system's own rename, which refuses a name that already exists
(``MoveFileExW`` without a replace, through ``os.rename`` in the layer). As on macOS, an interruption can leave a
partial file only in the staging folder, which nothing reads; leftovers there are inert and are removed by
``discard()`` or a later ``prepare_publication()``.

Two things cannot be promised here exactly as macOS promises them: nothing is held open between two operations, so
the staging folder is kept as the layer's ``Folder`` -- its final path and file number, re-checked by every operation,
which refuses a folder that another one took the place of -- and the rename may wait a moment while another program
holds the destination open, where the macOS call fails at once.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
import secrets

from . import private_files as _private_files
from .errors import UnsupportedSystem

RENAME_EXCL = 0x00000004
_staging: dict = {}


def publication_supported() -> bool:
    return True


def require_anonymous_publication() -> None:
    """Managed updates publish into a folder: a file waits in the staging folder until it is whole."""


def _staging_folder():
    """The staging folder this update prepared, refused when it was never prepared."""
    staging = _staging.get("folder")
    if staging is None:
        raise UnsupportedSystem("Publication staging was not prepared for this update")
    return staging


def _cross_device(directory=None) -> OSError:
    where = f" ({directory})" if directory is not None else ""
    return OSError(errno.EXDEV, "The publication staging directory is on a different file system" + where)


def _volume(folder) -> int:
    """The volume a folder is on, as the layer's stat names it."""
    return _private_files.stat_folder(folder).st_dev


def prepare_publication(staging) -> None:
    """Create the staging folder private to this user, remove its leftovers and keep it for this update.

    The folder is made private with the layer's own rules and refused when it is a link, when it is not this user's or
    when it holds access outside it. Only the files this module names (``.publish-*``) are removed from it."""
    path = Path(staging).absolute()
    folder = _private_files.open_folder(_private_files.require_private_directory(path, create=True))
    try:
        for name in _private_files.list_entries(folder):
            if name.startswith(".publish-"):
                _private_files.remove_entry(folder, name, missing_ok=True)
    except BaseException:
        folder.close()
        raise
    previous = _staging.pop("folder", None)
    if previous is not None:
        previous.close()
    _staging["folder"] = folder


def require_same_device(*directories) -> None:
    """Refuse, before any effect, a publication destination on another volume than the staging folder.

    A read-only preflight for callers that publish several files in a row: each folder is opened without following a
    link and its volume is compared with the already-validated staging folder, so a mismatch is found before the first
    publication rather than by the one that happens to need staging."""
    volume = _volume(_staging_folder())
    for directory in directories:
        folder = _private_files.open_folder(directory)
        try:
            if _volume(folder) != volume:
                raise _cross_device(directory)
        finally:
            folder.close()


class Pending:
    """A written-but-unpublished file: ``fd`` is open for writing; ``publish()`` gives it its name exactly once."""

    def __init__(self, fd, staging_folder=None, staged=None):
        self.fd, self.staging_folder, self.staged, self.published = fd, staging_folder, staged, False


def anonymous_file(dir_fd, *, read: bool = False) -> Pending:
    """A new file, private to this user, that will be published into the folder: a ``Folder`` or its path."""
    staging = _staging_folder()
    if _volume(staging) != _volume(dir_fd):
        raise _cross_device()
    name = ".publish-" + secrets.token_hex(16)
    descriptor = _private_files.open_entry(staging, name, (os.O_RDWR if read else os.O_WRONLY) | os.O_CREAT | os.O_EXCL)
    try:
        _private_files.set_private(descriptor, mode=_private_files.FILE_MODE)
    except BaseException:
        os.close(descriptor)
        raise
    return Pending(descriptor, staging, name)


def publish(pending: Pending, dir_fd, name: str) -> None:
    """Give a fully written and synced file its name in the folder; FileExistsError if the name already exists.

    The folder is a ``Folder`` or its path, as everywhere else in the layer. The rename is the system's own: it keeps
    the file itself, refuses a name that exists (so a link at the destination is never followed and never replaced) and
    cannot cross a volume, which ``require_same_device`` checks before the first publication."""
    if pending.published:
        raise OSError(errno.EINVAL, "File already published")
    try:
        _private_files.rename_entry_exclusive(pending.staging_folder, pending.staged, name, target_folder=dir_fd)
    except PermissionError as error:
        # Windows reports a rename onto a name it cannot replace as access denied (a folder at the name, or a file
        # another program holds); macOS reports the same case as a name that exists, so the caller sees one error.
        folder = _private_files.open_folder(dir_fd)
        try:
            _private_files.stat_entry(folder, name)
        except FileNotFoundError:
            raise error from None
        finally:
            folder.close()
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name) from None
    pending.published = True


def discard(pending: Pending) -> None:
    """Close the file; an unpublished staged file is removed."""
    try:
        if pending.staged is not None and not pending.published:
            _private_files.remove_entry(pending.staging_folder, pending.staged, missing_ok=True)
    finally:
        os.close(pending.fd)