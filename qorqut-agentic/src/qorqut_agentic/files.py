from __future__ import annotations

import errno
import os
import stat
import threading
import time
import uuid
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from qorqut_system import platform as _platform
from qorqut_system import private_files

from .errors import AgenticError, ConflictError, StateConflictError, UnsafePathError
from .util import sha256_hex

AREAS = ("roles", "operations", "overseer", "plugins", "user-preferences")
TMP_PREFIX = ".agentic-tmp-"
MAX_PATH_LENGTH = 1024
MAX_COMPONENT_LENGTH = 255
# A digest is reused only if the file was this long unchanged when it was hashed: a rewrite within the granularity of the
# filesystem's timestamps can leave them and the size as they were.
DIGEST_SETTLE_NS = 2_000_000_000
DIGEST_CACHE_LIMIT = 20000
# What a ``SharedSource`` keeps in memory: files up to this size, up to this many bytes together.
SHARED_FILE_BYTES = 1 << 20
SHARED_BYTES = 32 << 20
# Called with the seconds that each walk of the whole tree took, where the context sets it.
WALKED = ContextVar("tree_walked", default=None)
# There ``st_ctime`` is the creation time, so the change time is read separately.
_CHANGE_TIME_APART = _platform.family() == "windows"


def _changed(target, name=None):
    return private_files.changed_at(target, name) if _CHANGE_TIME_APART else None


def _identity(info: os.stat_result, changed: int | None = None) -> tuple:
    """What any rewrite or replacement of a file disturbs; ends with its mtime and change time."""
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns if changed is None else changed)


def _unsafe(message, path):
    return UnsafePathError(message, details={"path": path})


def _too_large(rel, limit, **more):
    return AgenticError(f"file is larger than {limit} bytes: {rel}", code="limit_exceeded",
                        details={"path": rel, **more, "limit": limit})


def split_path(rel: object, *, field: str = "path") -> tuple[str, ...]:
    if not isinstance(rel, str) or not rel:
        raise _unsafe(f"{field} must be a non-empty string", rel)
    if len(rel) > MAX_PATH_LENGTH:
        raise _unsafe(f"{field} is too long", rel[:80])
    if rel.startswith("/") or "\\" in rel:
        raise _unsafe(f"{field} must be a relative POSIX path: {rel!r}", rel)
    if any(ch < " " or ch == "\x7f" for ch in rel):
        raise _unsafe(f"{field} contains control characters", rel)
    parts = tuple(rel.split("/"))
    for part in parts:
        if part in ("", ".", ".."):
            raise _unsafe(f"{field} has an empty, '.' or '..' component: {rel!r}", rel)
        if len(part) > MAX_COMPONENT_LENGTH:
            raise _unsafe(f"{field} has a component that is too long", rel[:80])
        if part.lower() == ".git":
            raise _unsafe(f"{field} may not name .git: {rel!r}", rel)
        if part.startswith(TMP_PREFIX):
            raise _unsafe(f"{field} uses the reserved prefix {TMP_PREFIX}: {rel!r}", rel)
    return parts


@dataclass(frozen=True)
class FileEntry:
    sha256: str
    size: int


class SafeTree:
    """Files below ``root``. Paths are opened one folder at a time, so that no link is ever followed."""

    def __init__(self, root: Path | str):
        self.root = os.fspath(root)
        self._digests: dict[str, tuple[tuple, FileEntry]] = {}  # path: identity when hashed, digest

    def _open_dir(self, parts, *, create=False):
        folder = private_files.open_folder(self.root)
        for depth, name in enumerate(parts, 1):
            with closing(folder):
                try:
                    child = private_files.open_folder(folder, name)
                except FileNotFoundError:
                    if not create:
                        return None
                    try:
                        private_files.make_folder(folder, name, mode=0o755)
                    except FileExistsError:
                        pass
                    private_files.sync_folder(folder)
                    child = private_files.open_folder(folder, name)
                except OSError as exc:
                    if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                        raise
                    where = "/".join(parts[:depth])
                    if self._kind_at(folder, name) == "symlink":
                        raise _unsafe(f"path traverses a symlink: {where}", where) from exc
                    raise ConflictError(f"a parent of the path is not a directory: {where}", details={
                        "conflicts": [{"path": where, "reason": "parent_is_file"}]}) from exc
            folder = child
        return folder

    @contextmanager
    def _parent(self, rel, *, create=False, strict=True):
        """``(folder, name)``; the folder is ``None`` where it is missing or, unless ``strict``, no folder."""
        *parents, name = split_path(rel)
        try:
            folder = self._open_dir(parents, create=create)
        except ConflictError:
            if strict:
                raise
            folder = None
        try:
            yield folder, name
        finally:
            if folder is not None:
                folder.close()

    @staticmethod
    def _kind_at(folder, name):
        try:
            kind = stat.S_IFMT(private_files.stat_entry(folder, name).st_mode)
        except FileNotFoundError:
            return "missing"
        return {stat.S_IFLNK: "symlink", stat.S_IFREG: "file", stat.S_IFDIR: "dir"}.get(kind, "other")

    def kind(self, rel: str) -> str:
        """``missing``, ``file``, ``dir``, ``symlink`` or ``other``."""
        with self._parent(rel, strict=False) as (folder, name):
            return "missing" if folder is None else self._kind_at(folder, name)

    def _load(self, folder, name, rel, max_bytes=None):
        """``(bytes, identity)`` or ``None``; the identity is ``None`` unless the file had settled and held still."""
        try:
            fd = private_files.open_read(folder, name, nonblock=True)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _unsafe(f"path is a symlink: {rel}", rel) from exc
            raise
        try:
            info = os.fstat(fd)
            identity = _identity(info, _changed(fd))
            if not stat.S_ISREG(info.st_mode):
                raise _unsafe(f"path is not a regular file: {rel}", rel)
            if max_bytes is not None and info.st_size > max_bytes:
                raise _too_large(rel, max_bytes, size=info.st_size)
            data = bytearray()
            while chunk := os.read(fd, 1 << 20):
                data += chunk
                if max_bytes is not None and len(data) > max_bytes:
                    raise _too_large(rel, max_bytes)
            read_at = time.time_ns()
            settled = (identity == _identity(os.fstat(fd), _changed(fd)) and len(data) == info.st_size
                       and read_at - max(identity[-2:]) >= DIGEST_SETTLE_NS)
            return bytes(data), identity if settled else None
        finally:
            os.close(fd)

    def read(self, rel: str, *, max_bytes: int | None = None) -> bytes | None:
        with self._parent(rel, strict=False) as (folder, name):
            found = None if folder is None else self._load(folder, name, rel, max_bytes)
        return found and found[0]

    def digest(self, rel: str) -> FileEntry | None:
        data = self.read(rel)
        return None if data is None else FileEntry(sha256_hex(data), len(data))

    @staticmethod
    def _mode_at(folder, name):
        return private_files.mode_of(private_files.stat_entry(folder, name), mask=0o7777)

    def mode(self, rel: str) -> int | None:
        with self._parent(rel) as (folder, name):
            try:
                return None if folder is None else self._mode_at(folder, name)
            except FileNotFoundError:
                return None

    def write_atomic(self, rel: str, data: bytes, *, mode: int | None = None) -> None:
        """Without ``mode`` a file keeps its own; a new one gets 0o644."""
        with self._parent(rel, create=True) as (folder, name):
            kind = self._kind_at(folder, name)
            if kind == "symlink":
                raise _unsafe(f"path is a symlink: {rel}", rel)
            if kind not in ("file", "missing"):
                raise ConflictError(f"path exists and is not a regular file: {rel}",
                                    details={"conflicts": [{"path": rel, "reason": "is_directory"}]})
            if mode is None:
                mode = self._mode_at(folder, name) if kind == "file" else 0o644
            temporary = TMP_PREFIX + uuid.uuid4().hex
            fd = private_files.open_entry(folder, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
            try:
                rest = memoryview(data)
                while rest:
                    rest = rest[os.write(fd, rest):]
                private_files.set_private(fd, mode=mode)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                private_files.rename_entry(folder, temporary, name)
            except BaseException:
                try:
                    private_files.remove_entry(folder, temporary, missing_ok=True)
                except OSError:
                    pass
                raise
            private_files.sync_folder(folder)

    def delete(self, rel: str, *, prune: bool = True) -> bool:
        """``prune`` also removes the folders this leaves empty, but never the one at the top."""
        with self._parent(rel) as (folder, name):
            kind = "missing" if folder is None else self._kind_at(folder, name)
            if kind == "missing":
                return False
            if kind != "file":
                raise _unsafe(f"refusing to delete a {kind}: {rel}", rel)
            private_files.remove_entry(folder, name)
            private_files.sync_folder(folder)
        parents = rel.split("/")[:-1]
        while prune and len(parents) > 1:
            name = parents.pop()
            folder = self._open_dir(parents)
            if folder is None:
                break
            with closing(folder):
                try:
                    private_files.remove_folder(folder, name)
                    private_files.sync_folder(folder)
                except OSError:
                    break
        return True

    def _scan(self, folder, parts=(), *, temporary=False):
        """``(open folder, name, path, kind)`` of everything below but folders, in the order of the names."""
        with private_files.scan_folder(folder) as found:
            entries = sorted(found, key=lambda entry: entry.name)
        for entry in entries:
            name = entry.name
            if name.lower() == ".git" or name.startswith(TMP_PREFIX) and not temporary:
                continue
            path = (*parts, name)
            kind = "symlink" if entry.is_symlink() else "file" if entry.is_file(follow_symlinks=False) else "other"
            if entry.is_dir(follow_symlinks=False):
                try:
                    child = private_files.open_folder(folder, name)
                except OSError:
                    pass
                else:
                    with closing(child):
                        yield from self._scan(child, path, temporary=temporary)
                    continue
            yield folder, name, "/".join(path), kind

    def _below(self, prefix):
        parts = split_path(prefix) if prefix else ()
        folder = self._open_dir(parts)
        if folder is not None:
            with closing(folder):
                yield from self._scan(folder, parts)

    def sweep_temp_files(self) -> int:
        removed = 0
        with closing(self._open_dir(())) as root:
            for folder, name, _, _ in self._scan(root, temporary=True):
                if name.startswith(TMP_PREFIX):
                    try:
                        private_files.remove_entry(folder, name)
                        removed += 1
                    except OSError:
                        pass
        return removed

    def walk(self, prefix: str = "") -> Iterator[tuple[str, str]]:
        for _, _, rel, kind in self._below(prefix):
            yield rel, kind

    def inventory(self, prefix: str = "") -> tuple[dict[str, FileEntry], dict[str, str]]:
        files: dict[str, FileEntry] = {}
        special: dict[str, str] = {}
        for folder, name, rel, kind in self._below(prefix):
            if kind != "file":
                special[rel] = kind
            elif entry := self._digest_at(folder, name, rel):
                files[rel] = entry
        if len(self._digests) > DIGEST_CACHE_LIMIT:
            self._digests.clear()
        return files, special

    def _digest_at(self, folder, name, rel):
        try:
            current = _identity(private_files.stat_entry(folder, name), _changed(folder, name))
        except FileNotFoundError:
            return None
        known = self._digests.get(rel)
        if known and known[0] == current:
            return known[1]
        split_path(rel)
        loaded = self._load(folder, name, rel)
        if loaded is None:
            return None
        data, identity = loaded
        entry = FileEntry(sha256_hex(data), len(data))
        self._digests.pop(rel, None)
        if identity:
            self._digests[rel] = identity, entry
        return entry


def legacy_content(tree: SafeTree) -> bool:
    """Whether the retired ``packages`` folder holds anything but empty folders."""
    count = 0

    def same(*infos):
        if len({(i.st_dev, i.st_ino, i.st_mode, i.st_mtime_ns, i.st_ctime_ns) for i in infos}) > 1:
            raise StateConflictError("Legacy directory changed during inspection")

    def holds_content(parent, name, parts):
        nonlocal count
        before = private_files.stat_entry(parent, name)
        if not stat.S_ISDIR(before.st_mode):
            return True
        with closing(private_files.open_folder(parent, name)) as folder:
            opened = private_files.stat_folder(folder)
            same(before, opened)
            with private_files.scan_folder(folder) as entries:
                for entry in entries:
                    count += 1
                    if count > 100000 or len(parts) > 63:
                        raise AgenticError("Legacy directory inspection limit exceeded", code="limit_exceeded")
                    path = (*parts, entry.name)
                    split_path("/".join(path))
                    if holds_content(folder, entry.name, path):
                        return True
            same(opened, private_files.stat_folder(folder), private_files.stat_entry(parent, name))
            return False

    with closing(private_files.open_folder(tree.root)) as root:
        if tree._kind_at(root, "packages") == "missing":
            return False
        try:
            return holds_content(root, "packages", ("packages",))
        except FileNotFoundError as exc:
            raise StateConflictError("Legacy directory changed during inspection") from exc


class DiskSource:
    def __init__(self, tree: SafeTree, prefix: str | None = None):
        self.tree = tree
        self.prefix = prefix
        self.files: dict[str, FileEntry] = {}
        self.special: dict[str, str] = {}
        self._cache: dict[str, bytes] = {}
        started, walked = time.perf_counter(), WALKED.get() if prefix is None else None
        try:
            self._walk(tree, prefix)
        finally:
            if walked is not None:
                walked(time.perf_counter() - started)

    def _walk(self, tree, prefix):
        self.legacy_nonempty = prefix is None and legacy_content(tree)
        for area in (*AREAS, "packages") if prefix is None else (prefix,):
            files, special = tree.inventory(area)
            self.files.update(files)
            self.special.update(special)
            if prefix is None and area == "packages" and (files or special):
                self.legacy_nonempty = True

    def read(self, rel: str, *, max_bytes: int | None = None) -> bytes:
        data = self._cache.get(rel)
        if data is None:
            data = self.tree.read(rel, max_bytes=max_bytes)
            if data is None or rel not in self.files or sha256_hex(data) != self.files[rel].sha256:
                raise StateConflictError(f"file changed while it was being read: {rel}", details={"path": rel})
            self._keep(rel, data)
        elif max_bytes is not None and len(data) > max_bytes:
            raise _too_large(rel, max_bytes)
        return data

    def _keep(self, rel, data):
        self._cache[rel] = data


class StaleSource(Exception):
    """The files are no longer those of a ``SharedSource``. No answer to a caller, so no ``AgenticError``."""


class SharedSource(DiskSource):
    """The files of ``source``, without walking them again, for the reads of all threads."""

    def __init__(self, source: DiskSource):
        vars(self).update(vars(source), _cache={}, _kept=0, _mutex=threading.Lock())

    def read(self, rel: str, *, max_bytes: int | None = None) -> bytes:
        try:
            return super().read(rel, max_bytes=max_bytes)
        except (StateConflictError, UnsafePathError) as exc:
            raise StaleSource(rel) from exc

    def _keep(self, rel, data):
        with self._mutex:
            if rel not in self._cache and len(data) <= SHARED_FILE_BYTES and self._kept + len(data) <= SHARED_BYTES:
                self._cache[rel] = data
                self._kept += len(data)


class OverlaySource:
    """``base`` with files written (bytes) or deleted (``None``)."""

    def __init__(self, base: DiskSource, changes: dict[str, bytes | None]):
        self.base = base
        self.prefix = base.prefix
        self.legacy_nonempty = base.legacy_nonempty
        self.changes = {rel: data for rel, data in changes.items()
                        if base.prefix is None or rel.startswith(base.prefix + "/")}
        written = {rel: data if data is None else FileEntry(sha256_hex(data), len(data)) for rel, data in self.changes.items()}
        self.files = {rel: entry for rel, entry in {**base.files, **written}.items() if entry}
        self.special = {rel: kind for rel, kind in base.special.items() if rel not in self.changes}

    def read(self, rel: str) -> bytes:
        data = self.changes[rel] if rel in self.changes else self.base.read(rel)
        if data is None:
            raise KeyError(rel)
        return data
