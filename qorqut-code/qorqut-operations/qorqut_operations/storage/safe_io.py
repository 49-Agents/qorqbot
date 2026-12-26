"""Other processes may rename folders at any time, so no path is checked and then used: every component is opened without
following a link, and the parent stays open through the effect."""

from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path, PurePosixPath
import secrets
import stat

from qorqut_operations.errors import DomainError
from qorqut_system import private_files

_ANY = object()
# An earlier release may have left files with the second prefix behind.
TEMPORARY_PREFIXES = (".qorqut-", ".bazarlyk-")


@contextmanager
def walk(path, *, create=False, durable=False, what="Directory"):
    """An open directory, by its absolute path; ``durable`` syncs each folder in which a component is created."""
    descriptor = private_files.open_folder(path.anchor)
    try:
        for component in path.parts[1:]:
            try:
                child = private_files.open_child_folder(descriptor, component)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    private_files.make_folder(descriptor, component)
                except FileExistsError:
                    pass
                if durable:
                    private_files.sync_folder(descriptor)
                child = private_files.open_child_folder(descriptor, component)
            descriptor.close()
            descriptor = child
        yield descriptor
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise DomainError("forbidden", f"{what} path crosses a symbolic link or non-directory") from None
        raise
    finally:
        descriptor.close()


def _checked(path):
    path = Path(path).absolute()
    if ".." in path.parts or "\0" in str(path):
        raise DomainError("forbidden", "File path contains an invalid directory component")
    return path


def directory(path, *, create=False):
    return walk(_checked(path), create=create, what="File")


@contextmanager
def parent(path, *, create=False):
    path = _checked(path)
    if path == path.parent:
        raise DomainError("forbidden", "An ordinary file path is required")
    with directory(path.parent, create=create) as descriptor:
        yield descriptor, path.name


def below(root, relative_path, what):
    """The path of a registered ``what`` ("file" or "directory") under an existing ``root``."""
    relative = PurePosixPath(relative_path)
    if (not relative_path or relative.is_absolute() or ".." in relative.parts or "\0" in relative_path or "\\" in relative_path):
        raise DomainError("validation_error", f"Invalid registered {what} path")
    with directory(root):
        current = Path(root).absolute()
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise DomainError("forbidden", f"Registered {what} path crosses a symbolic link")
    return current


@contextmanager
def _file(descriptor, name, *, private=False):
    try:
        file = private_files.open_read(descriptor, name, nonblock=True)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DomainError("forbidden", "Managed target is a symbolic link") from None
        raise
    with os.fdopen(file, "rb") as stream:
        info = private_files.stat_folder(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise DomainError("forbidden", "Managed target is not an ordinary file")
        if private and not private_files.is_private(info):
            raise DomainError("forbidden", "Private file must have mode 0600")
        yield stream


def read_bytes(path, *, limit=None, private=False):
    with parent(path) as (descriptor, name), _file(descriptor, name, private=private) as stream:
        content = stream.read(-1 if limit is None else limit + 1)
    if limit is not None and len(content) > limit:
        raise DomainError("invalid_configuration", "Managed file exceeds its size limit")
    return content


def _hash_in(descriptor, name):
    try:
        with _file(descriptor, name) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def file_hash(path):
    try:
        with parent(path) as (descriptor, name):
            return _hash_in(descriptor, name)
    except FileNotFoundError:
        return None


def _expect(expected_hash, found, when):
    if found != expected_hash:
        raise DomainError("revision_conflict", f"Managed file changed {when}")


def atomic_write(path, content, *, mode=0o600, expected_hash=_ANY, enforce_mode=False):
    """Whether the file was replaced: one with this content already is not. An ``expected_hash`` of None expects no file."""
    with parent(path, create=True) as (descriptor, name):
        before = _hash_in(descriptor, name)
        if expected_hash is not _ANY:
            _expect(expected_hash, before, "before replacement")
        if before and before == hashlib.sha256(content).hexdigest() and (
                not enforce_mode or private_files.mode_of(private_files.stat_entry(descriptor, name), mask=0o7777) == mode):
            return False
        temporary = TEMPORARY_PREFIXES[0] + secrets.token_hex(16)
        file = private_files.create_file(descriptor, temporary, mode=mode)
        try:
            with os.fdopen(file, "wb") as stream:
                stream.write(content)
                private_files.set_private(stream.fileno(), mode=mode)
                stream.flush()
                os.fsync(stream.fileno())
            if expected_hash is not _ANY:
                _expect(expected_hash, _hash_in(descriptor, name), "while preparing replacement")
            private_files.rename_entry(descriptor, temporary, name)
            private_files.sync_folder(descriptor)
        finally:
            private_files.remove_entry(descriptor, temporary, missing_ok=True)
    return True


def unlink(path, *, expected_hash=_ANY, missing_ok=False):
    try:
        with parent(path) as (descriptor, name):
            if expected_hash is not _ANY:
                _expect(expected_hash, _hash_in(descriptor, name), "before deletion")
            private_files.remove_entry(descriptor, name)
            private_files.sync_folder(descriptor)
    except FileNotFoundError:
        if not missing_ok:
            raise


def mkdir(path):
    with directory(path, create=True):
        pass


def remove_empty_tree(path):
    def clear(descriptor):
        for name in private_files.list_entries(descriptor):
            child = private_files.open_child_folder(descriptor, name)
            try:
                clear(child)
            finally:
                child.close()
            private_files.remove_folder(descriptor, name)

    with directory(path) as descriptor:
        clear(descriptor)
    with parent(path) as (descriptor, name):
        private_files.remove_folder(descriptor, name)
