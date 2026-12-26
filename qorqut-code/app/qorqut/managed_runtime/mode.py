from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path

from . import state as layout

MANAGED = "managed"
TERMINAL = "terminal"
MODES = (MANAGED, TERMINAL)
FILE = "runtime.json"
MESSAGE_LIMIT = 400

_lock = threading.Lock()
_cache: dict = {}           # path -> (file signature, document)
_switching: set = set()     # paths; in memory only, so a switch cannot outlive its process


def mode_file(paths) -> Path:
    return layout.state_root(paths) / FILE


def _key(paths):
    try:
        return str(mode_file(paths))
    except (AttributeError, TypeError):
        return None


def _stored(paths) -> dict:
    """The document itself, shared with the cache; {} for a file that is missing, oversized or not ours."""
    key = _key(paths)
    if key is None:
        return {}
    try:
        info = os.stat(key)
    except (OSError, ValueError):
        with _lock:
            _cache.pop(key, None)
        return {}
    signature = info.st_ino, info.st_size, info.st_mtime_ns
    with _lock:
        seen, found = _cache.get(key, (None, None))
    if seen == signature:
        return found
    try:
        found = json.loads(Path(key).read_text()) if info.st_size <= 4096 else None
    except (OSError, ValueError):
        found = None
    if not isinstance(found, dict) or found.get("schema_version") != 1 or found.get("mode") not in MODES:
        found = {}
    with _lock:
        _cache[key] = signature, found
    return found


def current(paths) -> str:
    return _stored(paths).get("mode", MANAGED)


def is_terminal(paths) -> bool:
    return current(paths) == TERMINAL


def mode_of(paths, agent_id=None) -> str:
    return current(paths)


def document(paths) -> dict:
    return copy.deepcopy(_stored(paths))


def switching(paths) -> bool:
    with _lock:
        return _key(paths) in _switching


def _write(paths, change) -> dict:
    path = mode_file(paths)
    layout.private_directory(path.parent)
    if path.is_symlink():
        raise ValueError("The runtime setting cannot be a symlink")
    value = {"schema_version": 1, "mode": MANAGED, **document(paths)}
    change(value)
    layout.write_json_private(path, value)
    with _lock:
        _cache.pop(str(path), None)
    return document(paths)


def _check(mode):
    if mode not in MODES:
        raise ValueError("Agents run as managed sessions or in terminals")


def begin(paths, to, *, force=False) -> dict:
    """Closes the gate and leaves a journal; the mode changes only with ``commit``."""
    _check(to)
    journal = {"to": to, "started": layout.now_iso(), "pid": os.getpid(), "force": bool(force)}
    written = _write(paths, lambda value: value.update(pending=journal))
    with _lock:
        _switching.add(_key(paths))
    return written


def _end(paths, change) -> dict:
    try:
        return _write(paths, change)
    finally:
        with _lock:
            _switching.discard(_key(paths))


def _outcome(to, ok, message):
    return {"at": layout.now_iso(), "to": to, "ok": ok, "message": str(message)[:MESSAGE_LIMIT]}


def commit(paths, mode, *, message="") -> dict:
    _check(mode)

    def change(value):
        value.pop("pending", None)
        if value["mode"] != mode:
            value["previous"] = value["mode"]
        last = _outcome(mode, True, message)
        value.update(mode=mode, changed_at=last["at"], last=last)

    return _end(paths, change)


def abort(paths, *, to=None, message="") -> dict:
    def change(value):
        dropped = value.pop("pending", None) or {}
        target = to or dropped.get("to")
        if target in MODES:
            value["last"] = _outcome(target, False, message)

    return _end(paths, change)


def recover(paths):
    """At service start: drops and returns the journal of a process that died in a switch. Never raises."""
    try:
        pending = _stored(paths).get("pending")
        if isinstance(pending, dict):
            abort(paths, message="Qorqbot stopped in the middle of the switch. Nothing was changed; switch again.")
            return pending
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None
