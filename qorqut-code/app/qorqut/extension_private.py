"""No error here names a file, path or value or chains a cause."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import uuid

from qorqut_operations.contracts import DomainError

from .extensions import ASSET_NAME, EXTENSION_ID
from .private_files import fsync_directory, read_private_file, require_private_directory, write_private_file

MAX_BYTES = 65536  # read_private_file's own default bound, so what is written can be read back


def _refuse(message):
    return DomainError("invalid_configuration", message)


def _quietly(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except DomainError as problem:
        raise DomainError(problem.code, problem.message) from None
    except OSError:
        raise _refuse("An extension private file cannot be used") from None


class PrivateFolder:
    def __init__(self, instance_root, extension_id):
        if not isinstance(extension_id, str) or not EXTENSION_ID.fullmatch(extension_id):
            raise _refuse("An extension id is a lowercase name")
        root = Path(instance_root)
        if not root.is_absolute():
            raise _refuse("The instance folder must be an absolute path")
        self.extension_id = extension_id
        self._chain = (root / "private", root / "private" / "extensions", root / "private" / "extensions" / extension_id)

    @property
    def path(self):
        return self._chain[-1]

    @staticmethod
    def _name(name):
        # ASSET_NAME bars a leading dot, so no name meets the temporary files of `write`.
        if not isinstance(name, str) or not ASSET_NAME.fullmatch(name):
            raise _refuse("An extension private file name is one plain name")
        return name

    def _present(self):
        if not all(os.path.lexists(directory) for directory in self._chain):
            return False
        for directory in self._chain:
            _quietly(require_private_directory, directory)
        return True

    def _make(self):
        for directory in self._chain:
            _quietly(require_private_directory, directory, create=True)
        return self.path

    def _existing(self, name):
        path = self.path / self._name(name)
        return path if self._present() and os.path.lexists(path) else None

    def exists(self, name):
        try:
            info = os.lstat(self.path / self._name(name))
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode)

    def read(self, name, *, max_bytes=MAX_BYTES):
        path = self._existing(name)
        return None if path is None else _quietly(read_private_file, path, max_bytes=max_bytes)

    def write(self, name, data):
        name = self._name(name)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise _refuse("Extension private data is bytes")
        data = bytes(data)
        if len(data) > MAX_BYTES:
            raise _refuse("Extension private data is larger than a private file may be")
        directory = self._make()
        temporary = directory / f".{name}-{uuid.uuid4().hex}"
        try:
            _quietly(write_private_file, directory, temporary.name, data)
            _quietly(os.replace, temporary, directory / name)
            _quietly(fsync_directory, directory)
        finally:
            temporary.unlink(missing_ok=True)

    def remove(self, name):
        path = self._existing(name)
        if path is None:
            return
        if stat.S_ISDIR(_quietly(os.lstat, path).st_mode):
            raise _refuse("An extension private folder is not removed as a file")
        _quietly(os.unlink, path)
        _quietly(fsync_directory, self.path)

    def folder(self, name, *, create=False):
        name = self._name(name)
        if create:
            self._make()
        elif not self._present():
            raise _refuse("An extension private folder is missing")
        return _quietly(require_private_directory, self.path / name, create=create)
