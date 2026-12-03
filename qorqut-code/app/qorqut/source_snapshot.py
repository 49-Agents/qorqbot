"""Pure format-1 export integrity contract, shared by export, prepare and import.

This is a byte snapshot, not a signature or a working-tree cleanliness assertion.
No provider or host runtime imports are permitted here.

Every folder the walk enters is held open where the standard library can open one: that handle is the folder that was
checked, so a folder swapped for a link while the walk is inside it cannot be read through. A system whose C runtime
opens files only (Windows) has no folder handle, and its walk reads each folder by its path instead: the folder is
read before and after it is listed, refused there when it is a link or a junction, and refused when its identity
changed in between. A folder swapped away and back during its own listing is the one thing that walk cannot see.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat

MAX_MANIFEST = 4 * 1024 * 1024
MAX_FILE = 128 * 1024 * 1024
MAX_FILES = 100_000
MAX_TOTAL = 2 * 1024 * 1024 * 1024

# Opening a folder is what keeps the walk on the folder it checked. A system whose os module has no flag for that
# cannot open a folder at all, and its walk reads each folder by its path instead.
_FOLDER_FLAG = getattr(os, "O_DIRECTORY", 0)


class SnapshotError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SnapshotError("Duplicate JSON key: " + key)
        result[key] = value
    return result


def relative(value):
    if (not isinstance(value, str) or not value or "\\" in value or any(ord(c) < 32 for c in value)
            or any(p in {"", ".", ".."} or p.lower() == ".git" for p in value.split("/"))):
        raise SnapshotError("Unsafe export path: " + repr(value))
    return value


def _is_link(info):
    """Whether a stat result describes a link rather than what it points at.

    Windows has directory junctions beside symbolic links and its stat calls both reparse points; where the field or
    the flag does not exist the result reads no more than ``S_ISLNK``."""
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _inside(node, name):
    """A name and the folder it is read in: the folder's handle where the walk holds one, else the folder's path."""
    return (name, node) if isinstance(node, int) else (Path(node) / name, None)


def _folder_identity(path):
    """The identity of the real folder at ``path``, read through a link or a junction when one is there."""
    info = os.lstat(path)
    if _is_link(info):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
    return info


def _names_in(node):
    """The names in the folder the walk is in, checked before and after a folder that is read by its path."""
    if isinstance(node, int):
        return sorted(os.listdir(node))
    before = _folder_identity(node)
    names = sorted(os.listdir(node))
    after = _folder_identity(node)
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
        raise SnapshotError("Export folder changed while it was read: " + str(node))
    return names


def _entry_info(node, name):
    """The identity and kind of one entry, without following a final link."""
    path, folder = _inside(node, name)
    return os.stat(path, dir_fd=folder, follow_symlinks=False)


def _link_target(node, name):
    """What the link called ``name`` in the walk's folder points at, exactly as the system writes it."""
    path, folder = _inside(node, name)
    return os.readlink(path, dir_fd=folder)


def _open_checked(path, folder, flags):
    """Open a file whose final name is never a link, with the checks of every system.

    The systems that have the no-follow flag refuse a link inside the open itself. Every system also reads the name
    first and then requires the opened file to be the very file it read, so a link at the name, and a file swapped in
    between the two reads, are refused as well."""
    before = os.stat(path, dir_fd=folder, follow_symlinks=False)
    if _is_link(before):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), dir_fd=folder)
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_child(node, name):
    """Enter the folder called ``name``, so that the walk stays on the folder that was checked."""
    path, folder = _inside(node, name)
    if not _FOLDER_FLAG:
        _folder_identity(path)
        return Path(path)
    return os.open(path, os.O_RDONLY | _FOLDER_FLAG | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC, dir_fd=folder)


def _close_child(node):
    """Close the walk's handle on a folder, where the walk holds one."""
    if isinstance(node, int):
        os.close(node)


def _directory(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise SnapshotError("Export paths must be explicit and absolute")
    if not _FOLDER_FLAG:
        node = Path(path.anchor)
        for part in path.parts[1:]:
            node = node / part
            _folder_identity(node)
        return node
    # The path's own anchor, so a path on another drive keeps its drive (on Unix the anchor is "/").
    fd = os.open(path.anchor, os.O_RDONLY | _FOLDER_FLAG | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            child = _open_child(fd, part)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def validate_manifest(value):
    if (not isinstance(value, dict) or set(value) != {"format", "components"} or type(value["format"]) is not int
            or value["format"] != 1 or not isinstance(value["components"], list) or not 1 <= len(value["components"]) <= 1000):
        raise SnapshotError("Expected a format 1 SOURCE-MANIFEST.json")
    names, destinations = set(), set()
    for c in value["components"]:
        if not isinstance(c, dict) or "snapshot_sha256" not in c:
            raise SnapshotError("Export lacks snapshot integrity data; re-export with the current export-source.py")
        if set(c) != {"name", "destination", "commit", "tree", "snapshot_sha256"}:
            raise SnapshotError("Invalid source component fields")
        if not isinstance(c["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", c["name"]) or c["name"] in names:
            raise SnapshotError("Invalid or duplicate component name")
        dest = relative(c["destination"])
        if dest == "SOURCE-MANIFEST.json" or dest.startswith("SOURCE-MANIFEST.json/") or dest in destinations:
            raise SnapshotError("Invalid or duplicate component destination")
        for key, size in (("commit", 40), ("tree", 40), ("snapshot_sha256", 64)):
            if not isinstance(c[key], str) or not re.fullmatch(r"[0-9a-f]{" + str(size) + r"}", c[key]):
                raise SnapshotError("Invalid " + key + " in source component " + c["name"])
        names.add(c["name"])
        destinations.add(dest)
    return value


def _snapshot_walk(root, *, exclude=()):
    """Collect sorted path/kind/content/mode records without following symlinks.

    Exclusions are relative descendant component roots, validated as directories.
    File descriptors pin the directories and reject replacements with symlinks. A system without folder descriptors
    reads each folder by its path and checks that it is the same folder before and after it is listed.
    """
    excludes = {relative(p) for p in exclude}
    records, directories, total, entries = [], [], 0, 0
    root = Path(root)
    def walk(node, prefix=""):
        nonlocal total, entries
        for name in _names_in(node):
            entries += 1
            path = relative(prefix + name)
            if entries > MAX_FILES or len(path.split("/")) > 64 or len(path) > 4096:
                raise SnapshotError("Export exceeds snapshot path bounds")
            info = _entry_info(node, name)
            if path in excludes:
                if not stat.S_ISDIR(info.st_mode):
                    raise SnapshotError("Nested component is not a real directory: " + path)
                continue
            if stat.S_ISDIR(info.st_mode):
                directories.append(path)
                child = _open_child(node, name)
                try:
                    walk(child, path + "/")
                finally:
                    _close_child(child)
            elif stat.S_ISLNK(info.st_mode):
                target = _link_target(node, name)
                resolved = os.path.normpath(os.path.join(os.path.dirname(path), target))
                if not target or os.path.isabs(target) or resolved == ".." or resolved.startswith("../"):
                    raise SnapshotError("Symlink escapes component: " + path)
                if any(resolved == p or resolved.startswith(p + "/") for p in excludes):
                    raise SnapshotError("Symlink crosses nested ownership: " + path)
                records.append({"path": path, "kind": "symlink", "target": target})
            elif stat.S_ISREG(info.st_mode):
                file_path, folder = _inside(node, name)
                # The bytes must be the file's own: Windows' C runtime translates line breaks on a descriptor opened
                # without its binary flag, so a file with other line endings would read short and be refused below.
                file = _open_checked(file_path, folder,
                                     os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
                                     | getattr(os, "O_BINARY", 0))
                try:
                    before = os.fstat(file)
                    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE:
                        raise SnapshotError("Unsupported or oversized export file: " + path)
                    sha, size = hashlib.sha256(), 0
                    while chunk := os.read(file, min(65536, MAX_FILE - size + 1)):
                        size += len(chunk)
                        if size > MAX_FILE:
                            raise SnapshotError("Oversized export file: " + path)
                        sha.update(chunk)
                    after = os.fstat(file)
                    signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mode, s.st_mtime_ns, s.st_ctime_ns)
                    if signature(before) != signature(after) or size != before.st_size:
                        raise SnapshotError("Export changed while reading: " + path)
                    total += size
                    records.append({"path": path, "kind": "file", "sha256": sha.hexdigest(), "executable": bool(before.st_mode & 0o111)})
                finally:
                    os.close(file)
            else:
                raise SnapshotError("Unsupported export file type: " + path)
            if len(records) > MAX_FILES or total > MAX_TOTAL:
                raise SnapshotError("Export exceeds snapshot bounds")
    fd = _directory(root)
    try:
        walk(fd)
    finally:
        _close_child(fd)
    return sorted(records, key=lambda r: r["path"]), sorted(directories)


def _snapshot_records(root, *, exclude=()):
    return _snapshot_walk(root, exclude=exclude)[0]


def snapshot_sha256(root, *, exclude=()):
    return hashlib.sha256(canonical(_snapshot_records(root, exclude=exclude))).hexdigest()


def component_observations(root, component, components):
    dest = component["destination"]
    descendants = [c["destination"][len(dest) + 1:] for c in components if c["destination"].startswith(dest + "/")]
    # A descendant may have intervening path components; all must be real directories.
    for child in descendants:
        fd = _directory(Path(root) / dest / child)
        _close_child(fd)
    return _snapshot_walk(Path(root) / dest, exclude=descendants)


def component_records(root, component, components):
    return component_observations(root, component, components)[0]


def component_digest(root, component, components):
    return hashlib.sha256(canonical(component_records(root, component, components))).hexdigest()


def validate_export(root):
    """Read the bounded public manifest and verify every component before use."""
    root = Path(root)
    directory = _directory(root)
    try:
        path, folder = _inside(directory, "SOURCE-MANIFEST.json")
        fd = _open_checked(path, folder, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise SnapshotError("SOURCE-MANIFEST.json must be a regular file")
            raw = handle.read(MAX_MANIFEST + 1)
    finally:
        _close_child(directory)
    if len(raw) > MAX_MANIFEST:
        raise SnapshotError("Source manifest exceeds its bound")
    manifest = validate_manifest(json.loads(raw, object_pairs_hook=unique_object))
    for c in manifest["components"]:
        if component_digest(root, c, manifest["components"]) != c["snapshot_sha256"]:
            raise SnapshotError("Export snapshot changed for " + c["name"] + "; re-export and prepare again")
    return manifest, hashlib.sha256(raw).hexdigest()