from functools import partial
import logging

import anyio

from qorqut.errors import domain_error_from_agentic
from qorqut.transport.results import response
from qorqut_agentic.authoring import MAX_FILE_BYTES
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.files import DiskSource, split_path
from qorqut_agentic.layout import AREAS, editable, require_editable
from qorqut_agentic.util import load_yaml
from qorqut_operations.contracts import DomainError, OperationResult

from . import editor_recovery
from .editor_checks import check_change
from .support import digest, encoded

PROTECTED = frozenset(("roles", "operations", "overseer"))
AUTHOR = {"name": "Owner", "email": "owner@localhost"}
LOG = logging.getLogger(__name__)
_MEDDLED = "The commit failed and the file or its staged state was changed meanwhile"


def matches(parts):
    return parts[:2] == ["root", "agentic-layer"]


def _invalid(message, **details):
    return DomainError("validation_error", message, details=details or None)


def _internal(message, path):
    return DomainError("internal_error", message, details={"path": path})


def _text(data):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _extension(source, parts):
    """The id of the extension that owns the plugin folder at ``parts[:2]``, from the folder's manifest."""
    manifest = "/".join(parts[:2]) + "/agentic.yaml"
    if len(parts) < 2 or parts[0] != "plugins" or manifest not in source.files:
        return None
    try:
        value = load_yaml(_text(source.read(manifest)) or "")
    except ValueError:
        return None
    for key in ("native", "extension"):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) and value else None


def _source(layer):
    layer.catalog.ctx.require_no_recovery(publications_only=True)
    return DiskSource(layer.catalog.ctx.tree)


def tree(layer):
    with layer.catalog.ctx.store.lock(exclusive=False):
        source = _source(layer)
        areas = [{"name": area, "path": area, "type": "folder", "protected": area in PROTECTED, "children": []} for area in AREAS]
        folders = {area["path"]: area for area in areas}
        for path, info in sorted(source.files.items()):
            parts = path.split("/")
            if parts[0] not in AREAS:
                continue
            try:
                split_path(path)
            except AgenticError:
                continue  # The editor could not address it.
            parent = folders[parts[0]]
            for depth in range(2, len(parts)):
                folder = "/".join(parts[:depth])
                if folder not in folders:
                    folders[folder] = {"name": parts[depth - 1], "path": folder, "type": "folder", "children": []}
                    if depth == 2 and parts[0] == "plugins":
                        folders[folder]["extension"] = _extension(source, parts)
                    parent["children"].append(folders[folder])
                parent = folders[folder]
            parent["children"].append({"name": parts[-1], "path": path, "type": "file", "size": info.size,
                                       "editable": editable(path), "text": _text(source.read(path)) is not None})
        return {"areas": areas}


def _path(path):
    parts = split_path(path)
    if parts[0] not in AREAS or len(parts) < 2:
        raise DomainError("not_found", "File is outside the agentic areas")
    return parts


def read_file(layer, path):
    parts = _path(path)
    with layer.catalog.ctx.store.lock(exclusive=False):
        source = _source(layer)
        if path not in source.files:
            raise DomainError("not_found", "File does not exist")
        data = source.read(path)
        content = _text(data)
        return {"path": path, "sha256": digest(data), "editable": editable(path), "extension": _extension(source, parts),
                "text": content is not None, **({} if content is None else {"content": content})}


def _require_clean_path(layer, path):
    git = layer.history.git
    if git.run(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--", path]).stdout:
        raise DomainError("revision_conflict", "This file has uncommitted changes in the layer")
    # check-ignore refuses the literal pathspecs every call here uses; a dry-run add gives the same answer.
    if git.run(["add", "--dry-run", "--ignore-missing", "--", path], ok_codes=(0, 1)).returncode:
        raise _invalid("Git ignores this file, so the editor cannot record a change to it", path=path)


def _commit_change(layer, view, principal_id, action, op, before, after, by_agent):
    path = op["path"]
    check_change(layer, view, op)
    mode = None if before is None else layer.catalog.ctx.tree.mode(path)
    _apply_and_commit(layer, principal_id, path, op, before, after, mode, action, by_agent)


def _apply_and_commit(layer, principal_id, path, op, before, after, mode, action, by_agent=None):
    """Journal, apply and commit one change. ``by_agent``: why an agent makes it, with the owner's approval."""
    if before is not None and len(before) > MAX_FILE_BYTES:
        raise _invalid("The original file is too large to restore", path=path, limit=MAX_FILE_BYTES)
    head = layer.history._head()
    record = editor_recovery.begin(layer, path, action, before, after, mode, head)
    try:
        result = layer.authoring.apply({
            "actor_id": principal_id, "actor_kind": "agent" if by_agent else "human",
            "reason": by_agent or f"Owner {action} in the dashboard", "source_refs": []}, [op])
    except Exception:
        if editor_recovery.original_matches(layer, path, before, mode):
            editor_recovery.clear(layer, record)
        raise
    if result["changed"]:
        record["change_id"] = result["change"]["change_id"]
        editor_recovery.update(layer, record)
        try:
            # Recovery recognizes the commit by its subject.
            layer.history.commit(f"Owner {action}: {path}" + (f"\n\n{by_agent}" if by_agent else ""), paths=[path], author=AUTHOR)
        except Exception as error:
            _undo_failed_commit(layer, record, error)
            return
    editor_recovery.clear(layer, record)


def _undo_failed_commit(layer, record, error):
    """Returns when the commit was made after all, and leaves its journal to the next recovery; raises otherwise."""
    path, outcome = record["path"], editor_recovery.classify(layer, record)
    if outcome == "link":
        LOG.error("Agentic layer commit completed but bookkeeping failed for %s", path, exc_info=error)
        return
    if outcome == "conflict":
        raise _internal(_MEDDLED, path) from error
    try:
        conflict = editor_recovery._recover(layer)
    except Exception as failure:
        LOG.exception("Agentic layer rollback failed for %s", path)
        raise _internal("The commit failed and rollback was incomplete", path) from failure
    if conflict or outcome == "obsolete" and layer.history._head() != record["prior_head"]:
        raise _internal(_MEDDLED, path) from error
    raise _internal("The file could not be committed; nothing was changed", path) from error


def require_recovered(layer):
    path = editor_recovery.recover(layer)
    if path is not None:
        raise DomainError("recovery_conflict", f"An interrupted change to {path} could not be finished or undone; "
                          "restore that file first", details={"path": path})


def _try_recover(layer):
    try:
        editor_recovery.recover(layer)
    except Exception:  # A read still answers.
        LOG.exception("Agentic layer editor recovery failed")


def _utf8(content):
    try:
        return content.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid("content must be valid UTF-8") from None


def save_file(layer, principal_id, body, view=None, by_agent=None):
    path, content, expected = body["path"], body["content"], body["expected_sha256"]
    _path(path)
    require_editable([path])
    if not isinstance(content, str):
        raise _invalid("content must be a string")
    after = _utf8(content)
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        _require_clean_path(layer, path)
        current = read_file(layer, path)
        if not current["text"]:
            raise _invalid("This file is not UTF-8 text")
        op = {"op": "edit", "path": path, "expected_sha256": expected, "content_base64": encoded(after)}
        _commit_change(layer, view, principal_id, "edit", op, current["content"].encode("utf-8"), after, by_agent)
    return {"sha256": digest(after)}


def create_file(layer, principal_id, body, view=None, by_agent=None):
    path, content = body["path"], body["content"]
    split_path(path)
    require_editable([path])
    if not isinstance(content, str) or not content.strip():
        raise _invalid("content must be a non-empty string")
    after = _utf8(content)
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        if layer.catalog.ctx.tree.kind(path) != "missing":
            raise DomainError("revision_conflict", "A file already exists at this path", details={"path": path})
        _require_clean_path(layer, path)
        op = {"op": "create", "path": path, "content_base64": encoded(after)}
        _commit_change(layer, view, principal_id, "create", op, None, after, by_agent)
    return {"sha256": digest(after)}


def delete_file(layer, principal_id, body, view=None, by_agent=None):
    path, expected = body["path"], body["expected_sha256"]
    split_path(path)
    require_editable([path])
    with layer.catalog.ctx.store.lock(exclusive=True):
        require_recovered(layer)
        _require_clean_path(layer, path)
        read_file(layer, path)
        op = {"op": "delete", "path": path, "expected_sha256": expected}
        _commit_change(layer, view, principal_id, "delete", op, layer.catalog.ctx.tree.read(path), None, by_agent)
    return {"deleted": True}


def domain_error(error, create=False):
    """The host's error for an ``AgenticError`` of an editor operation; ``create``: the operation was a file creation."""
    if error.code == "conflict" and not create:
        return DomainError("revision_conflict", error.message, retryable=True, details=error.details)
    code, message = {"conflict": ("revision_conflict", "A file already exists at this path"),
                     "protected_agentic_area": ("forbidden", error.message),
                     "unsafe_path": ("validation_error", error.message)}.get(error.code, (None, None))
    return DomainError(code, message, details=error.details) if code else domain_error_from_agentic(error)


async def route(runtime, request, context, parts, request_id):
    from qorqut.transport.http import checked_fields, read_json

    layer, endpoint = runtime.agentic_layer, (request.method, *parts[2:]) if matches(parts) else None
    writes = {("POST", "file"): (save_file, {"path", "content", "expected_sha256"}),
              ("POST", "file", "create"): (create_file, {"path", "content"}),
              ("POST", "file", "delete"): (delete_file, {"path", "expected_sha256"})}
    try:
        if request.method == "GET":  # A write recovers under its own lock.
            await anyio.to_thread.run_sync(_try_recover, layer)
        if endpoint == ("GET", "tree"):
            if request.query_params:
                raise _invalid("Unknown query parameter")
            call = partial(tree, layer)
        elif endpoint == ("GET", "file"):
            query = request.query_params.multi_items()
            if len(query) != 1 or query[0][0] != "path":
                raise _invalid("A single path is required")
            call = partial(read_file, layer, query[0][1])
        elif endpoint in writes:
            write, fields = writes[endpoint]
            body = await read_json(request, limit=24 * 1024 * 1024)
            checked_fields(body, fields, fields)
            call = partial(write, layer, context.principal_id, body, getattr(runtime, "agentic_view", None))
        else:
            raise DomainError("not_found", "Agentic layer endpoint is unavailable")
        value = await anyio.to_thread.run_sync(call)
    except AgenticError as error:
        raise domain_error(error, create=endpoint == ("POST", "file", "create")) from error
    result = response(OperationResult.ok(value, request_id=request_id))
    result.headers["Cache-Control"] = "private, no-store"
    return result
