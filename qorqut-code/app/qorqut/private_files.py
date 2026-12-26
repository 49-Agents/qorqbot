from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files as _layer
from qorqut_system.errors import PrivateFileError

DIRECTORY_MODE, FILE_MODE = _layer.DIRECTORY_MODE, _layer.FILE_MODE


def _checked(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except PrivateFileError as error:
        raise DomainError("invalid_configuration", str(error)) from error


def require_private_directory(path, *, create=False):
    return _checked(_layer.require_private_directory, path, create=create)


def read_private_file(path, *, max_bytes=65536, directory_check=True):
    return _checked(_layer.read_private_file, path, max_bytes=max_bytes, directory_check=directory_check)


def fsync_directory(path):
    return _checked(_layer.fsync_directory, path)


def write_private_file(directory, name, data):
    return _checked(_layer.write_private_file, directory, name, data)
