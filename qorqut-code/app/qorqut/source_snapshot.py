# Standard library only: release tools run this file by its path.
# A walk "node" is a folder descriptor, or a Path where folders cannot be opened (Windows).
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
_MANIFEST = "SOURCE-MANIFEST.json"
_HEX_LENGTHS = {"commit": 40, "tree": 40, "snapshot_sha256": 64}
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
    if (not isinstance(value, str) or re.search(r"[\x00-\x1f\\]", value)
            or any(part in ("", ".", "..") or part.lower() == ".git" for part in value.split("/"))):
        raise SnapshotError("Unsafe export path: " + repr(value))
    return value


def _is_link(info):
    # Windows junctions are reparse points, not symbolic links.
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _os_error(code, path):
    return OSError(code, os.strerror(code), str(path))  # the subclass follows the code


def _inside(node, name):
    """(path, folder descriptor) under which the system calls find name in node."""
    return (name, node) if isinstance(node, int) else (Path(node) / name, None)


def _folder_identity(path):
    info = os.lstat(path)
    if _is_link(info):
        raise _os_error(errno.ELOOP, path)
    if not stat.S_ISDIR(info.st_mode):
        raise _os_error(errno.ENOTDIR, path)
    return info


def _names_in(node):
    if isinstance(node, int):
        return sorted(os.listdir(node))
    before = _folder_identity(node)
    names = sorted(os.listdir(node))
    if not os.path.samestat(before, _folder_identity(node)):
        raise SnapshotError("Export folder changed while it was read: " + str(node))
    return names


def _open_checked(path, folder, flags):
    """Open a file that is no link, also where the system has no flag that refuses one."""
    before = os.stat(path, dir_fd=folder, follow_symlinks=False)
    if _is_link(before):
        raise _os_error(errno.ELOOP, path)
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), dir_fd=folder)
    try:
        if not os.path.samestat(os.fstat(descriptor), before):
            raise _os_error(errno.ELOOP, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_child(node, name):
    path, folder = _inside(node, name)
    if not _FOLDER_FLAG:
        _folder_identity(path)
        return Path(path)
    return os.open(path, os.O_RDONLY | _FOLDER_FLAG | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC, dir_fd=folder)


def _close_child(node):
    if isinstance(node, int):
        os.close(node)


def _directory(path):
    """The node of an absolute folder reached through no link; the caller closes a descriptor."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise SnapshotError("Export paths must be explicit and absolute")
    node = Path(path.anchor)
    if _FOLDER_FLAG:
        node = os.open(node, os.O_RDONLY | _FOLDER_FLAG | os.O_CLOEXEC)
    for part in path.parts[1:]:
        try:
            child = _open_child(node, part)
        finally:
            _close_child(node)
        node = child
    return node


def validate_manifest(value):
    if (not isinstance(value, dict) or set(value) != {"format", "components"} or type(value["format"]) is not int
            or value["format"] != 1 or not isinstance(value["components"], list)
            or not 1 <= len(value["components"]) <= 1000):
        raise SnapshotError("Expected a format 1 SOURCE-MANIFEST.json")
    names, destinations = set(), set()
    for item in value["components"]:
        if not isinstance(item, dict) or "snapshot_sha256" not in item:
            raise SnapshotError("Export lacks snapshot integrity data; re-export with the current export-source.py")
        if set(item) != {"name", "destination", *_HEX_LENGTHS}:
            raise SnapshotError("Invalid source component fields")
        name = item["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or name in names:
            raise SnapshotError("Invalid or duplicate component name")
        destination = relative(item["destination"])
        if destination == _MANIFEST or destination.startswith("SOURCE-MANIFEST.json/") or destination in destinations:
            raise SnapshotError("Invalid or duplicate component destination")
        for key, length in _HEX_LENGTHS.items():
            if not isinstance(item[key], str) or not re.fullmatch(f"[0-9a-f]{{{length}}}", item[key]):
                raise SnapshotError("Invalid " + key + " in source component " + name)
        names.add(name)
        destinations.add(destination)
    return value


def _signature(found):
    return found.st_dev, found.st_ino, found.st_size, found.st_mode, found.st_mtime_ns, found.st_ctime_ns


def _file_record(node, name, path):
    """(size, record) of one regular file."""
    # Without O_BINARY Windows translates line breaks, and the size check fails.
    descriptor = _open_checked(*_inside(node, name), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                               | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE:
            raise SnapshotError("Unsupported or oversized export file: " + path)
        sha, size = hashlib.sha256(), 0
        while chunk := os.read(descriptor, min(65536, MAX_FILE - size + 1)):
            size += len(chunk)
            if size > MAX_FILE:
                raise SnapshotError("Oversized export file: " + path)
            sha.update(chunk)
        if _signature(before) != _signature(os.fstat(descriptor)) or size != before.st_size:
            raise SnapshotError("Export changed while reading: " + path)
    finally:
        os.close(descriptor)
    return size, {"path": path, "kind": "file", "sha256": sha.hexdigest(),
                  "executable": bool(before.st_mode & 0o111)}


def _snapshot_walk(root, *, exclude=()):
    """(records, directory paths) below root, sorted by relative path; `exclude` are nested component folders."""
    excluded = {relative(path) for path in exclude}
    records, directories, total, entries = [], [], 0, 0

    def visit(node, prefix):
        nonlocal total, entries
        for name in _names_in(node):
            entries += 1
            path = relative(prefix + name)
            if entries > MAX_FILES or path.count("/") >= 64 or len(path) > 4096:
                raise SnapshotError("Export exceeds snapshot path bounds")
            entry, folder = _inside(node, name)
            mode = os.stat(entry, dir_fd=folder, follow_symlinks=False).st_mode
            if path in excluded:
                if not stat.S_ISDIR(mode):
                    raise SnapshotError("Nested component is not a real directory: " + path)
            elif stat.S_ISDIR(mode):
                directories.append(path)
                child = _open_child(node, name)
                try:
                    visit(child, path + "/")
                finally:
                    _close_child(child)
            elif stat.S_ISLNK(mode):
                target = os.readlink(entry, dir_fd=folder)
                resolved = os.path.normpath(os.path.join(os.path.dirname(path), target)) + "/"
                if not target or os.path.isabs(target) or resolved.startswith("../"):
                    raise SnapshotError("Symlink escapes component: " + path)
                if any(resolved.startswith(owned + "/") for owned in excluded):
                    raise SnapshotError("Symlink crosses nested ownership: " + path)
                records.append({"path": path, "kind": "symlink", "target": target})
            elif stat.S_ISREG(mode):
                size, record = _file_record(node, name, path)
                total += size
                records.append(record)
                if total > MAX_TOTAL:
                    raise SnapshotError("Export exceeds snapshot bounds")
            else:
                raise SnapshotError("Unsupported export file type: " + path)

    top = _directory(root)
    try:
        visit(top, "")
    finally:
        _close_child(top)
    return sorted(records, key=lambda record: record["path"]), sorted(directories)


def _snapshot_records(root, *, exclude=()):
    return _snapshot_walk(root, exclude=exclude)[0]


def snapshot_sha256(root, *, exclude=()):
    return hashlib.sha256(canonical(_snapshot_records(root, exclude=exclude))).hexdigest()


def component_observations(root, component, components):
    destination = component["destination"]
    nested = [other["destination"][len(destination) + 1:] for other in components
              if other["destination"].startswith(destination + "/")]
    base = Path(root) / destination
    # Every folder on the way to a nested component must be real.
    for child in nested:
        _close_child(_directory(base / child))
    return _snapshot_walk(base, exclude=nested)


def component_records(root, component, components):
    return component_observations(root, component, components)[0]


def component_digest(root, component, components):
    return hashlib.sha256(canonical(component_records(root, component, components))).hexdigest()


def validate_export(root):
    """(manifest, SHA-256 of its bytes), once every component matches its recorded digest."""
    top = _directory(root)
    try:
        descriptor = _open_checked(*_inside(top, _MANIFEST), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise SnapshotError("SOURCE-MANIFEST.json must be a regular file")
            raw = stream.read(MAX_MANIFEST + 1)
    finally:
        _close_child(top)
    if len(raw) > MAX_MANIFEST:
        raise SnapshotError("Source manifest exceeds its bound")
    manifest = validate_manifest(json.loads(raw, object_pairs_hook=unique_object))
    for item in manifest["components"]:
        if component_digest(root, item, manifest["components"]) != item["snapshot_sha256"]:
            raise SnapshotError("Export snapshot changed for " + item["name"] + "; re-export and prepare again")
    return manifest, hashlib.sha256(raw).hexdigest()
