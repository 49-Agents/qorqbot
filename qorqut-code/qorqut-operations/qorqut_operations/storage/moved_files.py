"""The instance's bounded, private, one-hop map of moved files."""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath

from qorqut_operations.contracts import DomainError
from . import safe_io

NAME = "moved-files.json"
MAX_BYTES = 16 * 1024 * 1024
MAX_PATH = 4096


def _invalid(message):
    return DomainError("invalid_configuration", "Moved files map: " + message)


def _path(value):
    if (not isinstance(value, str) or not value or len(value) > MAX_PATH or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise _invalid("invalid path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in (".", "..", "") for part in value.split("/")) or str(path) != value:
        raise _invalid("paths must be normalized and relative to the operations root")
    return value


def _validate(value):
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("moves"), list):
        raise _invalid("invalid schema")
    sources, destinations = set(), set()
    for entry in value["moves"]:
        if not isinstance(entry, dict) or set(entry) != {"from", "to", "moved_at", "by"}:
            raise _invalid("invalid entry")
        source, destination = _path(entry["from"]), _path(entry["to"])
        if (source == destination or source in sources or not isinstance(entry["moved_at"], str)
                or not entry["moved_at"] or not isinstance(entry["by"], str) or not entry["by"]):
            raise _invalid("invalid or duplicate entry")
        sources.add(source)
        destinations.add(destination)
    if sources & destinations:
        raise _invalid("redirect chains are not permitted")
    return value


def read(root):
    """Read and validate the map, or return the empty map when it has not been created."""
    try:
        raw = safe_io.read_bytes(root / ".runtime" / NAME, limit=MAX_BYTES, private=True)
    except FileNotFoundError:
        return {"schema_version": 1, "moves": []}
    try:
        return _validate(json.loads(raw))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _invalid("invalid JSON") from exc


def destination(root, relative):
    """Return a mapped destination, without following it or checking existence."""
    _path(relative)
    return next((move["to"] for move in read(root)["moves"] if move["from"] == relative), None)


def _prepare(root, entries):
    path = root / ".runtime" / NAME
    try:
        before = safe_io.read_bytes(path, limit=MAX_BYTES, private=True)
    except FileNotFoundError:
        before = None
    if before is None:
        data = {"schema_version": 1, "moves": []}
    else:
        try:
            data = _validate(json.loads(before))
        except (ValueError, UnicodeDecodeError) as exc:
            raise _invalid("invalid JSON") from exc
    indexed = {entry["from"]: entry for entry in data["moves"]}
    changed = False
    for entry in entries:
        existing = indexed.get(entry["from"])
        if existing is not None:
            if existing["to"] != entry["to"]:
                raise _invalid("a source already has a different destination")
            continue
        data["moves"].append(entry)
        indexed[entry["from"]] = entry
        changed = True
    _validate(data)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise _invalid("size limit exceeded")
    expected = None if before is None else hashlib.sha256(before).hexdigest()
    return path, raw, expected, changed


def check_append(root, entries):
    """Refuse an invalid, conflicting or oversized map before changing a source file."""
    _prepare(root, entries)


def append(root, entries):
    """Append moves atomically; retrying the same from/to is a no-op.

    The caller serializes writers. An expected hash also prevents replacing an independently changed map.
    """
    path, raw, expected, changed = _prepare(root, entries)
    if changed:
        safe_io.atomic_write(path, raw, expected_hash=expected, enforce_mode=True)
    return changed
