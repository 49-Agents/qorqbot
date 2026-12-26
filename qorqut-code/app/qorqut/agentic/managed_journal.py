import os
from pathlib import Path
import re

from qorqut.private_files import read_private_file, require_private_directory
from qorqut_agentic.layout import AREAS

from .layout_files import _journal_write, is_identity
from .layout_intent import MAX_HISTORY_ENTRIES, MAX_INTENT_BYTES, _conflict, parse_sealed
from .support import is_hex, relative
from .upgrade import history_directory

_NAME = re.compile(r"managed-(intent|journal)-([0-9a-f]{64})\.json\Z")
_PHASES = ("prepared", "files_published", "git_prepared", "ref_published", "index_publishing", "git_published", "feed_published",
           "binding_published", "complete")
_KEYS = {"schema_version", "phase", "plan_digest", "intent_sha256", "attribution", "prior_binding_sha256", "root", "gitdir",
         "head_identity", "initial_dirs", "created_dirs", "git", "index_publication", "provisioning", "prior_binding", "feed",
         "candidate_sha256", "result", "receipt_sha256"}


def read(path):
    return read_raw(path)[1]


def read_raw(path):
    """``(exact bytes, journal)``."""
    raw = read_private_file(path, max_bytes=MAX_INTENT_BYTES)
    return raw, _parse(path, raw)


def _parse(path, raw):
    try:
        value = parse_sealed(raw)
        folders = [value["initial_dirs"], value["created_dirs"]]
        if (set(value) != _KEYS or type(value["schema_version"]) is not int or value["schema_version"] != 1 or value["phase"] not in _PHASES
                or path.name != f"managed-journal-{value['plan_digest']}.json"
                or not all(is_hex(value[key]) for key in ("plan_digest", "intent_sha256", "prior_binding_sha256"))
                or not all(is_identity(value[key], mode=float("inf")) for key in ("root", "gitdir"))
                or not all(isinstance(found, dict) for found in folders) or set(folders[0]) & set(folders[1])
                or len(folders[0]) + len(folders[1]) > 100000 or (value["phase"] == "complete") != isinstance(value["result"], dict)):
            raise ValueError("invalid managed journal")
        for name, identity in (*folders[0].items(), *folders[1].items()):
            if relative(name).split("/", 1)[0] not in ("packages", *AREAS) or not is_identity(identity, mode=0o777):
                raise ValueError("invalid managed directory evidence")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise _conflict("Invalid managed journal") from exc


def write(path, value):
    _journal_write(path, value)


def discover(paths):
    """``{plan digest: {"intent": path, "journal": path}}`` of the updates that are not folded; a journal may be missing."""
    from . import managed_fold

    directory, result = history_directory(paths), {}
    if not os.path.lexists(directory):
        return result
    require_private_directory(directory)
    folded, names = managed_fold.folded(paths), os.listdir(directory)
    if len(names) > MAX_HISTORY_ENTRIES:
        raise _conflict("Managed history exceeds inspection bound")
    for name in sorted(names):
        if name.startswith((".managed-index-", ".agentic-layer.")):
            raise _conflict("Unfinished temporary private evidence")
        if not name.startswith("managed-"):
            continue
        match = _NAME.fullmatch(name)
        if not match:
            raise _conflict("Unknown managed evidence path")
        if match[2] not in folded:
            result.setdefault(match[2], {})[match[1]] = Path(directory) / name
    if any("intent" not in found for found in result.values()):
        raise _conflict("Managed journal lacks its intent")
    return result
