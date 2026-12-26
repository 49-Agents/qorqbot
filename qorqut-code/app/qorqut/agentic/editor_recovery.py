"""The journal of one dashboard file commit. It lies in the layer's state folder, next to the ``editor-commit-...``
folder that holds the original bytes, and either release of this code finishes a journal the other one wrote."""
import json
import logging
import os
from pathlib import Path
import shutil

from qorqut.atomic_write import atomic_write
from qorqut.private_files import fsync_directory as _sync_dir
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from . import support
from .support import encoded

JOURNAL = "editor-commit.json"
LOG = logging.getLogger(__name__)
_FOLDER = "editor-commit-"


def digest(data):
    return None if data is None else support.digest(data)


def _state(layer):
    return Path(layer.catalog.ctx.store.state_dir)


def _write(path, data):
    atomic_write(path, data, mode=0o600)
    _sync_dir(path.parent)


def original_matches(layer, path, before, mode):
    tree = layer.catalog.ctx.tree
    kind = tree.kind(path)
    if before is None:
        return kind == "missing"
    return kind == "file" and tree.mode(path) == mode and tree.digest(path).sha256 == digest(before)


def begin(layer, path, action, before, after, mode, prior_head):
    """Write the journal before the change; ``before`` or ``after`` is None where the file is absent."""
    if not original_matches(layer, path, before, mode):
        raise DomainError("revision_conflict", "This file changed before the edit could be applied", details={"path": path})
    state = _state(layer)
    if (state / JOURNAL).exists():
        raise RuntimeError("editor recovery journal already exists")
    folder = Path(private_files.make_temporary_folder(state, prefix=_FOLDER))  # Mode 0700.
    try:
        if before is not None:
            _write(folder / "before", before)
        _sync_dir(state)
        record = {"path": path, "action": action, "before": digest(before), "after": digest(after), "mode": mode,
                  "prior_head": prior_head, "change_id": None, "folder": folder.name}
        update(layer, record)
    except BaseException:
        shutil.rmtree(folder)
        raise
    return record


def update(layer, record):
    _write(_state(layer) / JOURNAL, json.dumps(record, sort_keys=True).encode("utf-8"))


def clear(layer, record):
    state = _state(layer)
    (state / JOURNAL).unlink(missing_ok=True)
    _sync_dir(state)  # The journal has to be gone before the original it names.
    shutil.rmtree(state / record["folder"], ignore_errors=True)
    _sync_dir(state)


def _git(layer, *arguments):
    return layer.history.git.run(list(arguments)).stdout


def _blob(layer, mode, oid):
    return mode.decode("ascii"), digest(_git(layer, "cat-file", "blob", oid.decode("ascii")))


def _index(layer, path):
    """``(mode, sha256)`` of the staged file, None when absent, False for anything but one ordinary entry."""
    raw = _git(layer, "ls-files", "--stage", "-z", "--", path)
    if not raw:
        return None
    row, _, rest = raw.partition(b"\0")
    fields, _, name = row.partition(b"\t")
    fields = fields.split()
    if rest or not raw.endswith(b"\0") or len(fields) != 3 or fields[2] != b"0" or os.fsdecode(name) != path:
        return False
    return _blob(layer, *fields[:2])


def _tree_entry(layer, head, path):
    """As ``_index``, for the file in commit ``head``."""
    raw = _git(layer, "ls-tree", "-z", head, "--", path) if head is not None else b""
    if not raw:
        return None
    mode, kind, oid = raw.split(b"\t", 1)[0].split()
    return kind == b"blob" and _blob(layer, mode, oid)


def _entry(sha, mode):
    return None if sha is None else ("100755" if mode & 0o111 else "100644", sha)


def _after_index(record):
    return _entry(record["after"], 0o644 if record["mode"] is None else record["mode"])


def _is_editor_commit(layer, record, head):
    parents = _git(layer, "rev-list", "--parents", "-n", "1", head).decode().split()
    subject = _git(layer, "log", "-1", "--format=%s", head).decode().rstrip("\n")
    return (record["change_id"] and parents == [head, *filter(None, [record["prior_head"]])]
            and [item["path"] for item in layer.history._commit_files(head)] == [record["path"]]
            and subject == f"Owner {record['action']}: {record['path']}")


def classify(layer, record):
    """``link`` (committed), ``obsolete`` (nothing to do), ``rollback`` or ``conflict`` (not safe to touch)."""
    path, tree = record["path"], layer.catalog.ctx.tree
    kind = tree.kind(path)
    if kind not in ("file", "missing"):
        return "conflict"
    current, mode = (tree.digest(path).sha256, tree.mode(path)) if kind == "file" else (None, None)
    new_mode = 0o644 if record["mode"] is None else record["mode"]
    after = _after_index(record)
    head = layer.history._head()
    moved = head != record["prior_head"]
    index, committed = _index(layer, path), _tree_entry(layer, head, path)
    is_after = current == record["after"] and mode in (None, new_mode)
    is_before = current == record["before"] and mode in (None, record["mode"])
    if moved and head is not None and is_after and index == committed == after and _is_editor_commit(layer, record, head):
        return "link"
    original_kept = (committed[1] if committed else None) == record["before"]
    if index == committed == _entry(current, mode) and (original_kept or moved):
        return "obsolete"
    if not moved and (is_after or is_before) and index in (committed, after):
        return "rollback"
    return "conflict"


def _recover(layer):
    """Finish or undo the journalled change; the path when that is not safe. Call under the exclusive layer lock."""
    state = _state(layer)
    if not (state / JOURNAL).exists():
        return None
    record = json.loads((state / JOURNAL).read_text("utf-8"))
    path, outcome = record["path"], classify(layer, record)
    if outcome == "conflict":
        return path
    if outcome == "obsolete" and layer.history._head() != record["prior_head"]:
        LOG.info("Editor recovery cleared obsolete journal for %s after HEAD changed", path)
    if outcome == "link":
        files = layer.changes.get(record["change_id"])["change"]["files"]
        if not any(item["path"] == path and item["after_sha256"] == record["after"] for item in files):
            return path
        commit = layer.history._head()
        try:
            layer.changes.link_commit(commit, {path: record["after"]})
        except Exception:
            LOG.error("Editor change linkage failed for %s at %s", path, commit)
    if outcome == "rollback" and not _roll_back(layer, record):
        return path
    clear(layer, record)
    return None


def _roll_back(layer, record):
    path, folder, before = record["path"], record["folder"], None
    if record["before"] is not None:
        if not folder.startswith(_FOLDER) or "/" in folder:
            return False
        before = (_state(layer) / folder / "before").read_bytes()
        if digest(before) != record["before"]:
            return False
    if not original_matches(layer, path, before, record["mode"]):
        undo = {"op": "delete" if before is None else "create" if record["after"] is None else "edit", "path": path}
        if before is not None:
            undo["content_base64"] = encoded(before)
        if before is None or record["after"] is not None:
            undo["expected_sha256"] = record["after"]
        layer.authoring._restore({"actor_id": "owner", "actor_kind": "human", "reason": "Recover interrupted dashboard edit",
                                  "source_refs": []}, undo, record["mode"])
    if _index(layer, path) != _tree_entry(layer, record["prior_head"], path):
        if record["prior_head"] is None:
            _git(layer, "rm", "--cached", "--ignore-unmatch", "-r", "--", path)
        else:
            _git(layer, "reset", "-q", "HEAD", "--", path)
    return True


def recover(layer):
    """As ``_recover``; takes the layer lock only when there is a journal."""
    if not (_state(layer) / JOURNAL).exists():
        return None
    with layer.catalog.ctx.store.lock(exclusive=True):
        return _recover(layer)
