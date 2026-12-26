"""A private map of ``{from, to, moved_at, by}`` entries, with paths relative to the instance's root and one hop each."""

from __future__ import annotations

import hashlib
import json

from qorqut_operations.contracts import DomainError

from . import safe_io

NAME = "moved-files.json"
MAX_BYTES = 16 * 1024 * 1024
MAX_PATH = 4096


def _invalid(message):
    return DomainError("invalid_configuration", "Moved files map: " + message)


def _path(value):
    if (not isinstance(value, str) or not 0 < len(value) <= MAX_PATH or "\\" in value
            or any(char < " " or char == "\x7f" for char in value)):
        raise _invalid("invalid path")
    if {"", ".", ".."} & set(value.split("/")):
        raise _invalid("paths must be normalized and relative to the operations root")
    return value


def _validate(value):
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("moves"), list):
        raise _invalid("invalid schema")
    destinations = {}
    for entry in value["moves"]:
        if not isinstance(entry, dict) or entry.keys() != {"from", "to", "moved_at", "by"}:
            raise _invalid("invalid entry")
        source, target = _path(entry["from"]), _path(entry["to"])
        if source == target or source in destinations or not all(isinstance(entry[name], str) and entry[name] for name in ("moved_at", "by")):
            raise _invalid("invalid or duplicate entry")
        destinations[source] = target
    if destinations.keys() & set(destinations.values()):
        raise _invalid("redirect chains are not permitted")
    return value


def _load(root):
    try:
        raw = safe_io.read_bytes(root / ".runtime" / NAME, limit=MAX_BYTES, private=True)
    except FileNotFoundError:
        return {"schema_version": 1, "moves": []}, None
    try:
        return _validate(json.loads(raw)), hashlib.sha256(raw).hexdigest()
    except ValueError as exc:
        raise _invalid("invalid JSON") from exc


def read(root):
    return _load(root)[0]


def destination(root, relative):
    _path(relative)
    return next((move["to"] for move in read(root)["moves"] if move["from"] == relative), None)


def _extended(root, entries):
    data, before = _load(root)
    moves, known = data["moves"], {move["from"]: move["to"] for move in data["moves"]}
    count = len(moves)
    for entry in entries:
        if entry["from"] not in known:
            known[entry["from"]] = entry["to"]
            moves.append(entry)
        elif known[entry["from"]] != entry["to"]:
            raise _invalid("a source already has a different destination")
    raw = (json.dumps(_validate(data), ensure_ascii=False, indent=2) + "\n").encode()
    if len(raw) > MAX_BYTES:
        raise _invalid("size limit exceeded")
    return raw, before, len(moves) > count


def check_append(root, entries):
    _extended(root, entries)


def append(root, entries):
    """Whether the map changed. The caller serializes the writers."""
    raw, before, changed = _extended(root, entries)
    if changed:
        safe_io.atomic_write(root / ".runtime" / NAME, raw, expected_hash=before, enforce_mode=True)
    return changed
