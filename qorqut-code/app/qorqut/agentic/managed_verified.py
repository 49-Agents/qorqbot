"""The private cache of retained updates that already passed their full proof.

It is not evidence: an entry counts only for exactly the same bytes, paths and code, anything unreadable is a miss, and
no failure here fails a check."""
from functools import lru_cache
import hashlib
import importlib
import json
import os
from pathlib import Path
import time

from qorqut.private_files import read_private_file, require_private_directory
from qorqut_system import private_files

from .support import HEX, is_hex

FORMAT = 1
_DIRECTORY = "agentic-verified"
_NAME = "managed-history.json"
_HEX = HEX[64]
_MAX_BYTES = 1 << 20
_MAX_ENTRIES = 512
_STALE_TEMPORARY = 3600
# Whatever the proof imports from outside the packages of code_identity(), apart from error types.
_HELPER_MODULES = ("qorqut.file_identity", "qorqut.instance_paths", "qorqut.native_paths", "qorqut.posix_files", "qorqut.private_files",
                   "qorqut.source_snapshot")
# The fields of a prior binding that the walk of the chain reads, in the order in which the cache file holds them.
PRIOR_KEYS = ("managed_upgrade", "instance_id", "root", "state", "initial_commit")
_PRIOR_REQUIRED = set(PRIOR_KEYS[1:])


@lru_cache(maxsize=1)
def code_identity():
    """The digest of every source file that takes part in a proof, computed once in a process."""
    files = [(name, "", Path(importlib.import_module(name).__file__)) for name in _HELPER_MODULES]
    for name in ("qorqut.agentic", "qorqut_agentic", "qorqut_system"):
        for folder in map(Path, importlib.import_module(name).__path__):
            files += [(name, path.relative_to(folder).as_posix(), path) for path in folder.rglob("*.py") if "__pycache__" not in path.parts]
    hasher = hashlib.sha256()
    for package, name, path in sorted(files):
        hasher.update(f"{package}\0{name}\0".encode() + hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


def location(paths):
    """The cache file; None when these paths have no runtime folder."""
    try:
        runtime = getattr(paths, "runtime", None)
        return None if runtime is None else Path(runtime) / _DIRECTORY / _NAME
    except Exception:
        return None


def node_key(paths, record_sha256, prior_sha256, intent_raw, journal_raw):
    from .upgrade import history_directory

    # BLAKE2b, because the intent is large and no other program compares this key.
    intent, journal = (hashlib.blake2b(raw, digest_size=32).hexdigest() for raw in (intent_raw, journal_raw))
    value = {"format": FORMAT, "code": code_identity(), "instance_root": str(paths.instance_root), "root": str(paths.agentic_root),
             "state": str(paths.agentic_runtime), "history": str(history_directory(paths)), "record": record_sha256, "prior": prior_sha256,
             "intent": intent, "journal": journal}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def facts(intent, prior):
    """What a later check of the present state needs of a proven update, and its prior binding as the walk reads it."""
    plan = intent["plan"]
    return {"plan_digest": plan["plan_digest"], "receipt_sha256": intent["receipt_sha256"],
            "identity": {key: plan["identity"][key] for key in ("root", "state")}, "changes": bool(plan["changes"]),
            "prior": {key: prior[key] for key in PRIOR_KEYS if key in prior}}


def _valid_facts(value):
    return (isinstance(value, dict) and set(value) == {"plan_digest", "receipt_sha256", "identity", "changes", "prior"}
            and is_hex(value["plan_digest"]) and is_hex(value["receipt_sha256"]) and type(value["changes"]) is bool
            and isinstance(value["identity"], dict) and set(value["identity"]) == {"root", "state"}
            and all(isinstance(item, dict) for item in value["identity"].values())
            and isinstance(value["prior"], dict) and _PRIOR_REQUIRED <= set(value["prior"]) <= set(PRIOR_KEYS))


def load(paths):
    """The remembered ``{key: facts}``; None when these paths cannot have a cache."""
    path = location(paths)
    if path is None:
        return None
    try:
        code_identity()
    except Exception:
        return None
    try:
        value = json.loads(read_private_file(path, max_bytes=_MAX_BYTES)) if os.path.lexists(path) else {}
        if value.get("format") != FORMAT:
            return {}
        return {key: entry for key, entry in value["entries"].items() if is_hex(key) and _valid_facts(entry)}
    except Exception:
        return {}


def remember(paths, key, value):
    """Add an entry and drop the oldest beyond the bound; whether it was written."""
    from .upgrade import _write_private_temp

    path = location(paths)
    if path is None or not (is_hex(key) and _valid_facts(value)):
        return False
    try:
        directory = require_private_directory(path.parent, create=True)
        entries = load(paths) or {}
        entries.pop(key, None)
        entries[key] = value
        while len(entries) > _MAX_ENTRIES:
            del entries[next(iter(entries))]
        raw = json.dumps({"format": FORMAT, "entries": entries}, separators=(",", ":")).encode() + b"\n"
        if len(raw) > _MAX_BYTES:
            return False
        _sweep(directory)
        temporary = _write_private_temp(directory, raw, prefix=f".{_NAME}.", suffix=".tmp")
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def _sweep(directory):
    """Remove what stopped writers left."""
    for name in private_files.walk_entries(directory):
        if name.startswith(f".{_NAME}.") and name.endswith(".tmp"):
            try:
                if time.time() - private_files.stat_entry(directory, name).st_mtime > _STALE_TEMPORARY:
                    private_files.remove_entry(directory, name)
            except OSError:
                pass
