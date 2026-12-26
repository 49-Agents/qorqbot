from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

from qorqut_operations.application.plans import page, page_position
from qorqut_operations.contracts import DomainError, canonical_bytes, new_id, utc_now
from qorqut_operations.tags.catalog import snapshot_order

from ... import schema as library
from ...input_modes import ACTION_DIGEST_PREFIX
from .schema import STATES

TERMINAL_STATES = ("published", "discarded")
OPERATIONS = ("add", "edit", "remove")
RESERVED_PREFIX = "foundation/actions/"
EDIT_PREFIX = "foundation/edits/"
CONTROLLED_PREFIXES = ("foundation/documents/", "foundation/instructions/", EDIT_PREFIX, ACTION_DIGEST_PREFIX)
# The payload member that only the interpreting model sees: no queue read shows it and it is never published.
ACTION_METADATA = "action_metadata"
OMITTED = object()
_REQUIRED = {"kind", "title", "origin"}
_VIEWED = ("id", "sequence", "input_kind", "operation", "item_id", "revision", "submitted_by", "created_at", "state",
           "context_event_id", "attempt")


def require(condition, message: str, code: str = "validation_error", **options):
    if not condition:
        raise DomainError(code, message, **options)


def text(value: Any, field: str) -> str:
    require(isinstance(value, str) and value.strip(), f"{field} must be a nonempty string")
    return value


def encode(value: Any) -> str:
    return canonical_bytes(value).decode()


def decode(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def scope_of(project_id) -> dict:
    return {"kind": "global"} if project_id is None else {"kind": "project", "project_id": project_id}


def insert(uow, table, **values):
    uow.connection.execute(f"INSERT INTO {table}({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                           tuple(values.values()))


def update(uow, table, columns, **match) -> bool:
    """Whether exactly one row held the values of ``match``, None included, and was changed."""
    return uow.connection.execute(
        f"UPDATE {table} SET {','.join(f'{name}=?' for name in columns)} WHERE {' AND '.join(f'{name} IS ?' for name in match)}",
        (*columns.values(), *match.values())).rowcount == 1


def require_system(uow, driver_id, may: str, *, write: bool = True) -> None:
    if write:
        uow.require_write()
    require(isinstance(driver_id, str) and uow.connection.execute(
        "SELECT 1 FROM principals WHERE id=? AND kind='system' AND active=1", (driver_id,)).fetchone(),
        f"Only the backend system principal may {may}", "forbidden")


def stored_input(uow, input_id):
    row = uow.connection.execute("SELECT * FROM context_inputs WHERE id=?", (input_id,)).fetchone()
    require(row, "Context input does not exist", "not_found")
    return row


def pending_control(uow, input_id):
    return uow.connection.execute("SELECT * FROM context_input_controls WHERE input_id=? AND status='pending'",
                                  (input_id,)).fetchone()


def event_ids(uow) -> set[str]:
    return {row[0] for table in ("context_inputs", "context_input_attempts") for row in uow.connection.execute(
        f"SELECT context_event_id FROM {table} WHERE context_event_id IS NOT NULL")}


def source_path(path: Any, *, controlled: bool = False) -> str:
    """``controlled`` allows the adapters' own prefixes: only for a stored path or an adapter's own admission."""
    try:
        library.source_path(text(path, "path"))
    except library.ContextError as error:
        raise DomainError("validation_error", str(error)) from None
    require(not path.startswith(RESERVED_PREFIX), "foundation/actions/ is reserved for accepted Action evidence")
    require(controlled or not path.startswith(CONTROLLED_PREFIXES),
            "foundation/documents/, foundation/instructions/, foundation/edits/ and foundation/action-digests/ belong to "
            "their controlled adapters")
    return path


def _metadata(value, adding):
    require(value is None or isinstance(value, dict) and set(value) <= _REQUIRED | {"origin_ref", "created_at"},
            "Metadata allows only kind, title, origin, origin_ref and created_at")
    require(not adding or value and _REQUIRED <= set(value),
            "A source addition requires kind, title and origin metadata")
    if value is None:
        return None
    for field, member in value.items():
        text(member, f"metadata {field}")
    require(value.get("kind") != "accepted_action" and value.get("origin") != "controlled_caller",
            "Metadata cannot claim the official Action input mode")
    return dict(value)


def general_arguments(operation: Any, path: Any, content: Any, metadata: Any, max_content_bytes: int | None, *,
                      controlled: bool = False) -> dict:
    require(operation in OPERATIONS, "operation must be add, edit or remove")
    source_path(path, controlled=controlled)
    if operation == "remove":
        require(content is None, "Removal must not supply content")
    else:
        try:
            size = len(text(content, "content").encode())
        except UnicodeEncodeError:
            raise DomainError("validation_error", "content must be valid UTF-8 text") from None
        require(max_content_bytes is None or size <= max_content_bytes,
                f"content exceeds the configured limit of {max_content_bytes} bytes")
    return {"operation": operation, "path": path, "content": content,
            "metadata": _metadata(metadata, operation == "add")}


def general_values(input_id: str, arguments: dict, submitted_by: str, at: str) -> dict:
    return {"id": input_id, "input_kind": "general", "operation": arguments["operation"],
            "payload_json": {**arguments, "submitted_by": submitted_by}, "submitted_by": submitted_by, "created_at": at}


def action_payload(revision: dict) -> dict:
    snapshot, withdrawn, submitter = revision["snapshot_json"], revision["operation"] == "remove", revision["recorded_by"]
    return {
        "action_ref": revision["action_id"], "revision_ref": f"{revision['action_id']}:{revision['revision']}",
        "operation": revision["operation"], "submitted_by": submitter,
        "tags": snapshot_order({name: tag[name] for name in ("id", "name", "project_id")}
                               for tag in snapshot["tag_snapshots"]),
        "related_objects": [] if withdrawn else snapshot["related_objects"], "scope": scope_of(revision["project_id"]),
        "provenance": {"performed_by": revision["performed_by"], "recorded_by": submitter,
                       **{name: snapshot.get(name) for name in ("origin", "category")},
                       **(revision["provenance_json"] or {})},
        ACTION_METADATA: deepcopy({
            "version": 1, "occurred": snapshot.get("occurred"), "refs": snapshot.get("refs", {}),
            "project_ids": snapshot.get("project_ids", []), "recorded_at": revision["created_at"],
            "withdrawn": withdrawn}),
        **({} if withdrawn else {"text": snapshot["text"]})}


def public_payload(payload: dict) -> dict:
    """Early versions stored the model-only metadata inside ``provenance``."""
    shown = {name: value for name, value in payload.items() if name != ACTION_METADATA}
    if isinstance(shown.get("provenance"), dict):
        shown["provenance"] = {name: value for name, value in shown["provenance"].items() if name != ACTION_METADATA}
    return shown


def admit_action_revision(ctx, revision: dict, uow, *, evidence=None) -> str:
    return enqueue_action(uow, action_id=revision["action_id"], revision=revision["revision"],
                          operation=revision["operation"], payload=action_payload(revision),
                          capture_evidence=evidence and (lambda stored: evidence(ctx, stored, uow)))


def enqueue_action(uow, *, action_id: str, revision: int, operation: str, payload: dict, capture_evidence=None) -> str:
    """``capture_evidence(stored revision)`` gives the excerpts that are frozen into the queued payload."""
    uow.require_write()
    inexact = "An Action Context input requires its exact accepted revision payload"
    require(operation in OPERATIONS and isinstance(payload, dict), inexact)
    row = uow.connection.execute("SELECT * FROM action_revisions WHERE action_id=? AND revision=?",
                                 (action_id, revision)).fetchone()
    require(row, "The accepted Action revision does not exist", "not_found")
    stored = {name: decode(row[name]) if name.endswith("_json") else row[name] for name in row.keys()}
    require(stored["operation"] == operation and payload == action_payload(stored), inexact)
    payload, input_id = deepcopy(payload), new_id()
    if capture_evidence is not None and operation != "remove":
        payload[ACTION_METADATA]["evidence"] = capture_evidence(stored)
    insert(uow, "context_inputs", id=input_id, project_id=stored["project_id"], input_kind="action", item_id=action_id,
           revision=revision, operation=operation, payload_json=encode(payload), submitted_by=stored["recorded_by"],
           created_at=utc_now())
    return input_id


def input_view(row, *, payload: bool = False, execution: Any = OMITTED) -> dict:
    """``payload`` adds the complete stored payload, model-only metadata included."""
    content = json.loads(row["payload_json"])
    summary = ("path",) if row["input_kind"] == "general" else ("action_ref", "revision_ref")
    return {**{name: row[name] for name in _VIEWED}, "scope": scope_of(row["project_id"]),
            "result": decode(row["result_json"]), "error": decode(row["error_json"]),
            "summary": {name: content[name] for name in summary},
            **({} if execution is OMITTED else {"execution": execution}), **({"payload": content} if payload else {})}


def no_executions(uow, row):
    require(row["input_kind"] != "general" or not json.loads(row["payload_json"])["path"].startswith(EDIT_PREFIX),
            "A graph-edit input exists but graph edits are not composed into the queue reads", "composition_error")


def _view(uow, row, executions, **options):
    return input_view(row, **options, **({"execution": executions(uow, row)} if executions else {}))


def detail(uow, row, executions=None) -> dict:
    result = _view(uow, row, executions, payload=True)
    for name, order in (("attempts", "attempt"), ("controls", "sequence")):
        result[name] = [
            {key.removesuffix("_json"): decode(item[key]) if key.endswith("_json") else item[key]
             for key in item.keys() if key not in ("input_id", "sequence", "project_id")}
            for item in uow.connection.execute(
                f"SELECT * FROM context_input_{name} WHERE input_id=? ORDER BY {order}", (row["id"],))]
    return result


def blocked_inputs(connection, project_id) -> dict:
    blocked, own = connection.execute(
        "SELECT EXISTS (SELECT 1 FROM context_inputs WHERE state='blocked'), (SELECT id FROM context_inputs "
        "WHERE state='blocked' AND project_id IS ? ORDER BY sequence LIMIT 1)", (project_id,)).fetchone()
    return {"queue_blocked": bool(blocked), "blocked_input_id": own}


def list_inputs(uow, project_id, arguments: dict, operation: str, principal_id: str, executions=None) -> dict:
    state, limit = arguments.get("state"), arguments.get("limit", 50)
    require(state is None or state in STATES, "state must be a known queue state")
    request = {"principal_id": principal_id, "limit": limit,
               **{name: arguments[name] for name in ("state", "cursor") if arguments.get(name)}}
    _, after = page_position(request, project_id, operation)
    rows = uow.connection.execute(
        "SELECT * FROM context_inputs WHERE project_id IS ? AND state=COALESCE(?,state) AND sequence>? "
        "ORDER BY sequence LIMIT ?", (project_id, state, after[0] if after else 0, limit + 1))
    selected, cursor = page([dict(row) for row in rows], request, project_id, operation,
                            key=lambda row: (row["sequence"],), reverse=False)
    return {"items": [_view(uow, row, executions) for row in selected], "next_cursor": cursor,
            **blocked_inputs(uow.connection, project_id)}


def lookup(uow, project_id, input_id: str):
    row = uow.connection.execute("SELECT * FROM context_inputs WHERE id=? AND project_id IS ?",
                                 (text(input_id, "input_id"), project_id)).fetchone()
    require(row, "Context input does not exist in this namespace", "not_found")
    return row
