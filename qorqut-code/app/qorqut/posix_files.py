from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_system import publication as _publication
from qorqut_system import retained as _retained
from qorqut_system.errors import UnsafePath, UnsupportedSystem

RENAME_EXCL, Pending = _publication.RENAME_EXCL, _publication.Pending


def _supported(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except UnsupportedSystem as error:
        raise DomainError("unsupported_platform", str(error)) from error


def immutable_database_uri(descriptor: int) -> str:
    return _retained.immutable_database_uri(descriptor)


def publication_supported() -> bool:
    return _publication.publication_supported()


def require_anonymous_publication() -> None:
    _supported(_publication.require_anonymous_publication)


def prepare_publication(staging) -> None:
    try:
        _supported(_publication.prepare_publication, staging)
    except UnsafePath as error:
        raise DomainError("unsafe_path", str(error)) from error


def require_same_device(*directories) -> None:
    _supported(_publication.require_same_device, *directories)


def anonymous_file(dir_fd, *, read: bool = False):
    return _supported(_publication.anonymous_file, dir_fd, read=read)


def publish(pending, dir_fd, name: str) -> None:
    """Raises FileExistsError when `name` is taken."""
    _supported(_publication.publish, pending, dir_fd, name)


def discard(pending) -> None:
    _publication.discard(pending)


def require_descriptor_socket_paths() -> None:
    _supported(_retained.require_descriptor_socket_paths)
