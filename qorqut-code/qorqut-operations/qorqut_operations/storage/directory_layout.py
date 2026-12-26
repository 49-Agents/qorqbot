from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
import re

from qorqut_operations.contracts import DomainError

ACTION = "create_directory_tree"
LAYOUT_TYPE = "empty-directory-tree"
LAYOUT_VERSION = 1
MAX_DIRECTORIES = 64
MAX_DEPTH = 8
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def layout_hash(directories: Iterable[str], unexpected: Iterable[str] = ()) -> str:
    """Describes a tree and never proves who made it. ``unexpected`` names whatever is no directory of the layout."""
    value = {"type": LAYOUT_TYPE, "version": LAYOUT_VERSION, "directories": sorted(directories)}
    if others := sorted(unexpected):
        value["unexpected"] = others
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _invalid(message):
    return DomainError("invalid_plan", message)


def _normalized(directories):
    if isinstance(directories, (str, bytes)):
        raise _invalid("A directory layout is a list of relative paths")
    layout = tuple(sorted(directories))
    listed = set(layout)
    if len(layout) > MAX_DIRECTORIES or len(listed) < len(layout):
        raise _invalid("A directory layout holds a bounded set of distinct paths")
    for path in layout:
        segments = path.split("/") if isinstance(path, str) else []
        if not 0 < len(segments) <= MAX_DEPTH or not all(map(SEGMENT.fullmatch, segments)):
            raise _invalid("A directory layout path is not a safe relative path")
        if len(segments) > 1 and path.rpartition("/")[0] not in listed:
            raise _invalid("A directory layout lists every parent directory")
    return layout


def directory_values(directories: Iterable[str]) -> dict:
    layout = _normalized(directories)
    return {"layout": LAYOUT_TYPE, "version": LAYOUT_VERSION, "directories": list(layout),
            "before_hash": None, "after_hash": layout_hash(layout)}


def checked_values(values) -> tuple[str, ...]:
    """The layout of values that are exactly what ``directory_values`` makes."""
    if (not hasattr(values, "keys") or set(values) != {"layout", "version", "directories", "before_hash", "after_hash"}
            or (values["layout"], values["version"], values["before_hash"]) != (LAYOUT_TYPE, LAYOUT_VERSION, None)
            or not isinstance(values["directories"], (list, tuple))):
        raise _invalid("Prepared directory effect has invalid fields")
    layout = _normalized(values["directories"])
    if values["after_hash"] != layout_hash(layout):
        raise _invalid("Prepared directory hash does not match its layout")
    return layout
