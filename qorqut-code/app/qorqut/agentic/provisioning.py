from __future__ import annotations

import os
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from .support import crosses_link, is_count

MODE = 0o700
ROOTS = (
    ("overseer", lambda paths: paths.operations / ".runtime" / "overseer"),
    ("overseer_archive", lambda paths: paths.overseer_archive),
    ("application_worktrees", lambda paths: paths.operations / ".agentic-worktrees"),
    ("application_states", lambda paths: paths.runtime / "agentic-worktrees"),
)
# The established folder of each root: only what lies below it has to be private.
BASES = {name: (lambda paths: paths.operations) if name == "application_worktrees" else (lambda paths: paths.runtime)
         for name, _ in ROOTS}


def _located(paths):
    return [(name, locate(paths), BASES[name](paths)) for name, locate in ROOTS]


def _refusal(path, prefix):
    if path.is_symlink():
        return "unsafe_symlink"
    if not path.exists():
        return None
    if not path.is_dir():
        return prefix + "not_directory"
    info = private_files.stat_folder(path)
    if not private_files.is_mine(info):
        return prefix + "owner"
    return None if private_files.is_private(info) else prefix + "permissions"


def _unsafe_parent(path: Path, base: Path):
    while path != base:
        if reason := _refusal(path, "unsafe_parent_"):
            return reason
        path = path.parent
    return None


def inspect(path: Path, base: Path):
    """``missing``, ``ready`` or the ``unsafe_...`` reason that refuses this path."""
    if reason := _unsafe_parent(path, base):
        return reason
    # The walk above skips a path that is its own base.
    return (_refusal(path, "unsafe_") or "ready") if path.exists() else "missing"


def plan(paths) -> dict:
    items = [{"name": name, "path": str(path), "state": inspect(path, base)} for name, path, base in _located(paths)]
    conflicts = [{"path": item["path"], "reason": item["state"]} for item in items if item["state"].startswith("unsafe_")]
    return {"schema_version": 1, "mode": "0700", "items": items, "complete": not conflicts, "conflicts": conflicts}


def identity(folder):
    """What proves later that a root, given as a path or an open folder, is still the same one."""
    info = private_files.stat_folder(folder)
    return {"device": info.st_dev, "inode": info.st_ino, "mode": private_files.mode_of(info, mask=0o7777),
            "uid": private_files.owner_of(info)}


def is_identity(value):
    return isinstance(value, dict) and set(value) == {"device", "inode", "mode", "uid"} and all(map(is_count, value.values()))


def receipt(items):
    """The result of a provisioning that found these planned ``items`` and created the missing ones."""
    names = {state: [item["name"] for item in items if item["state"] == state] for state in ("missing", "ready")}
    return {"schema_version": 1, "mode": "0700", "created": names["missing"], "preserved": names["ready"],
            "items": [{**item, "state": "ready"} for item in items]}


def _unavailable(message):
    return DomainError("overseer_storage_unavailable", message)


def _create_root(paths, name):
    """Create one missing root durably and return its identity."""
    found = next(((path, base) for known, path, base in _located(paths) if known == name), None)
    if found is None:
        raise _unavailable("Unknown private provisioning root")
    path = found[0]
    if inspect(*found) != "missing":
        raise _unavailable("The private provisioning root is no longer missing")
    if not path.is_absolute() or crosses_link(path.parent):
        raise _unavailable("Unsafe private provisioning parent")
    parent = private_files.open_folder(path.parent)
    try:
        private_files.make_folder(parent, path.name, mode=MODE)
        child = private_files.open_child_folder(parent, path.name)
        try:
            private_files.set_private(child, mode=MODE)
            private_files.sync_folder(child)
            created = identity(child)
            private_files.sync_folder(parent)
        finally:
            child.close()
    finally:
        parent.close()
    return created


def apply(paths) -> dict:
    """Create the missing roots; an unsafe one is refused, never repaired."""
    established = paths.operations / ".runtime"
    if established.is_symlink() or not established.is_dir():
        raise _unavailable("The Operations .runtime parent must exist before private provisioning")
    names = {"missing": [], "ready": []}
    for name, path, base in _located(paths):
        state = inspect(path, base)
        if state not in names:
            raise _unavailable(f"Cannot provision {name}: {state}; repair the path explicitly, never silently")
        names[state].append(name)
        if state == "ready":
            continue
        if path.parent not in (paths.operations, paths.runtime) and not path.parent.is_dir():
            os.makedirs(path.parent, mode=MODE)
            private_files.set_private(path.parent, mode=MODE)
        os.mkdir(path, MODE)
        private_files.set_private(path, mode=MODE)
    return {"schema_version": 1, "mode": "0700", "created": names["missing"], "preserved": names["ready"],
            "items": plan(paths)["items"]}
