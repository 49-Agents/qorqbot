"""Exclusive publication of a fully written file on Windows: not available in this first version.

The only callers are the offline package update and the managed layout upgrade, which publish a written file into a
folder that is held open. Windows has no folder handle that is passed from function to function, and the update runs
through the app there rather than through such a handle, so every operation of this service refuses with its reason
instead of a caller missing an import.
"""

from __future__ import annotations

from .errors import UnsupportedSystem

RENAME_EXCL = 0x00000004
_MESSAGE = ("Offline managed instruction/layout upgrades publish a file into an open folder, which this system has no form of; the package update runs through the app on Windows")


class Pending:
    """A written-but-unpublished file; the first Windows version cannot publish one."""

    def __init__(self, fd, staging_fd=None, staged=None):
        self.fd, self.staging_fd, self.staged, self.published = fd, staging_fd, staged, False


def publication_supported() -> bool:
    return False


def require_anonymous_publication() -> None:
    raise UnsupportedSystem(_MESSAGE)


def prepare_publication(staging) -> None:
    raise UnsupportedSystem(_MESSAGE)


def require_same_device(*directories) -> None:
    require_anonymous_publication()


def anonymous_file(dir_fd: int, *, read: bool = False) -> Pending:
    require_anonymous_publication()


def publish(pending: Pending, dir_fd: int, name: str) -> None:
    require_anonymous_publication()


def discard(pending: Pending) -> None:
    import os
    os.close(pending.fd)