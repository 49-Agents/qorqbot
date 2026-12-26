from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from uuid import UUID

from qorqut_operations.contracts import new_id, plain

from ...schema import FULL_HASH, matches, sha256
from ..queue.queue import event_ids, general_values, require, stored_input, text
from .schema import EXECUTION, METADATA, PREFIX

INTEGRITY = "graph_edit_integrity"
UNBOUND = "graph_edit_unbound"
BINDING_ERRORS = (INTEGRITY, UNBOUND)
COMPOSITION = "composition_error"


@dataclass(frozen=True)
class Admission:
    input_id: str
    reserved_event_id: str
    plan_digest: str
    expected_revision: str


def source_path(event_id: str) -> str:
    return f"{PREFIX}{event_id}.txt"


def is_reserved(payload: dict) -> bool:
    return isinstance(payload, dict) and str(payload.get("path")).startswith(PREFIX)


def _select(uow, sql, parameters=()):
    try:
        return uow.connection.execute(sql, parameters)
    except sqlite3.OperationalError as error:
        require("no such table: context_graph_edits" not in str(error), "The context_graph_edits storage contribution is "
                "required by the Context queue and is not composed into this database", COMPOSITION)
        raise


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def check_delegation(attribution: dict, code: str = "validation_error") -> None:
    require("delegation" in attribution, "The graph edit's attribution must say whether the caller was delegated (null for a "
            "direct caller)", code)
    held = attribution["delegation"]
    require(held is None or isinstance(held, dict) and set(held) == {"binding_id", "assignment_id", "generation"}
            and attribution.get("principal_kind") == "agent" and _canonical_uuid(held["binding_id"])
            and _canonical_uuid(held["assignment_id"]) and type(held["generation"]) is int and held["generation"] > 0,
            "A delegated graph edit records exactly its binding, assignment and positive generation on an agent principal", code)


def reserved_event_ids(uow) -> set[str]:
    return {row[0] for row in _select(uow, "SELECT reserved_event_id FROM context_graph_edits")}


def taken_event_ids(uow) -> set[str]:
    return reserved_event_ids(uow) | event_ids(uow)


def _is_text_of(content, plan):
    try:
        return json.loads(content) == plan
    except ValueError:
        return None


def check_relation(plan, content, digest, event_id, revision, attribution, submitted_by, targets, *,
                   code: str = "validation_error") -> None:
    require(matches("[a-z0-9]{5}", event_id), "The reserved Context event ID is five lowercase letters or digits", code)
    require(matches("[0-9a-f]{64}", digest) and matches(FULL_HASH, revision),
            "A graph edit needs its plan digest and a full published base commit", code)
    require(isinstance(plan, dict) and plan.get("expected_revision") == revision,
            "The graph-edit plan must be for its recorded base", code)
    require(isinstance(content, str), "The graph-edit source text is missing", code)
    same = _is_text_of(content, plan)
    require(same is not None, "The graph-edit source text is not a plan", code)
    require(same and sha256(content.encode()) == digest, "The graph-edit source text is not exactly its plan and digest", code)
    require(isinstance(attribution, dict) and all(isinstance(attribution.get(name), str) and attribution[name]
                                                  for name in ("principal_id", "principal_kind"))
            and attribution["principal_id"] == submitted_by, "The graph edit's attribution must name its submitter", code)
    check_delegation(attribution, code)
    require(isinstance(targets, list) and all(isinstance(item, dict) and isinstance(item.get("kind"), str)
                                              and isinstance(item.get("id"), str) for item in targets),
            "The graph edit's target evidence is a list of kind/ID subjects", code)


def admit(builder, uow, *, plan: dict, content: str, plan_digest: str, reserved_event_id: str, attribution: dict,
          targets: list, project_id: str | None, max_content_bytes: int | None = None) -> Admission:
    """``content`` is the canonical text of the normalized plan and ``plan_digest`` the SHA-256 of its bytes."""
    ctx = builder.ctx
    require(project_id == ctx.project_id, "A graph edit is queued in the caller's selected scope", "forbidden")
    size = len(text(content, "content").encode())
    require(max_content_bytes is None or size <= max_content_bytes,
            f"content exceeds the configured limit of {max_content_bytes} bytes")
    plan, attribution, targets = plain(plan), plain(attribution), plain(targets)
    revision = plan.get("expected_revision") if isinstance(plan, dict) else None
    check_relation(plan, content, plan_digest, reserved_event_id, revision, attribution, ctx.principal_id, targets)
    require(attribution["principal_kind"] == ctx.principal.kind, "The graph edit's attribution must name its submitter")
    require(attribution["delegation"] is None,
            "The graph edit's attribution carries no delegation: durable delegation is gone", "forbidden")
    require(reserved_event_id not in taken_event_ids(uow), "The reserved Context event ID is already used; prepare the edit "
            "again", "conflict", details={"reserved_event_id": reserved_event_id})
    input_id, path, project = new_id(), source_path(reserved_event_id), {"project_id": project_id}
    builder.record("context_graph_edits", input_id, None, {
        "input_id": input_id, "reserved_event_id": reserved_event_id, "plan_digest": plan_digest,
        "expected_revision": revision, "plan_json": plan, "attribution_json": attribution, "targets_json": targets},
        label=f"Graph edit {reserved_event_id}", **project)
    builder.record("context_inputs", input_id, None, {**general_values(
        input_id, {"operation": "add", "path": path, "content": content, "metadata": dict(METADATA)}, ctx.principal_id,
        builder.at), **project}, label=path, **project)
    builder.effects.append(f"Queues one explicit graph edit (Context event {reserved_event_id}) in the shared Context order. "
                           "Nothing is published until the backend driver rechecks the caller's current authority and that "
                           "nothing the plan depends on changed since its base, and runs exactly this plan on the published "
                           "head with no model.")
    return Admission(input_id, reserved_event_id, plan_digest, revision)


def execution_facts(binding: dict) -> dict:
    return {"kind": EXECUTION, **{name: binding[name] for name in ("plan_digest", "expected_revision", "reserved_event_id")}}


def load(uow, input_id: str) -> dict | None:
    row = stored_input(uow, input_id)
    stored = _select(uow, "SELECT * FROM context_graph_edits WHERE input_id=?", (input_id,)).fetchone()
    payload = json.loads(row["payload_json"])
    if stored is None:
        require(row["input_kind"] != "general" or not is_reserved(payload),
                "This input uses the reserved graph-edit path but has no graph-edit binding", UNBOUND)
        return None
    require(row["input_kind"] == "general", "A graph-edit binding belongs to a GENERAL input", INTEGRITY)
    event_id, submitter, content = stored["reserved_event_id"], row["submitted_by"], payload.get("content")
    require(row["operation"] == "add" and payload == {"operation": "add", "path": source_path(event_id), "content": content,
                                                      "metadata": METADATA, "submitted_by": submitter},
            "The input no longer matches its graph-edit binding", INTEGRITY)
    result = {"input_id": input_id, "project_id": row["project_id"], "reserved_event_id": event_id,
              "plan_digest": stored["plan_digest"], "expected_revision": stored["expected_revision"],
              **{name: json.loads(stored[f"{name}_json"]) for name in ("plan", "attribution", "targets")},
              "content": content, "submitted_by": submitter}
    check_relation(result["plan"], content, result["plan_digest"], event_id, result["expected_revision"],
                   result["attribution"], submitter, result["targets"], code=INTEGRITY)
    return result


class ExecutionFacts:
    def __call__(self, uow, row) -> dict | None:
        binding = load(uow, row["id"])
        return binding and execution_facts(binding)
