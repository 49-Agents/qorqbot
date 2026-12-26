from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TableSpec:
    keys: tuple[str, ...]
    scope_column: str | None = None
    mutable: bool = True
    revision_column: str | None = "revision"


_BY_ID = TableSpec(("id",))
_PROJECT_ITEM = TableSpec(("project_id", "id"), "project_id")

CORE_TABLES = {
    "installation": _BY_ID,
    "principals": _BY_ID,
    "projects": _BY_ID,
    "project_person_details": TableSpec(("project_id", "principal_id"), "project_id"),
    "agent_profiles": TableSpec(("agent_id",)),
    "signoffs": TableSpec(("id",), "review_project_id", revision_column="status_revision"),
    "idempotency_receipts": TableSpec(("principal_id", "target_namespace", "operation_name", "idempotency_key"),
                                      mutable=False, revision_column=None),
    "apply_receipts": _BY_ID,
    "resource_claims": TableSpec(("target_namespace", "resource_type", "resource_id"), revision_column=None),
    "maintenance_state": _BY_ID,
    "routines": TableSpec(("namespace", "id"), "project_id", revision_column=None),
    "routine_runs": TableSpec(("id",), "project_id"),
    "routine_slots": TableSpec(("namespace", "routine_id", "target_namespace")),
    "jobs": TableSpec(("id",), "project_id"),
    "relationships": _PROJECT_ITEM,
    "context_reviews": TableSpec(("project_id", "id"), "project_id", mutable=False, revision_column=None),
    "context_review_states": TableSpec(("project_id", "relationship_id", "item_type", "item_id"), "project_id"),
}

CORE_IMMUTABLE_FIELDS = {
    "signoffs": frozenset({
        "review_scope_kind", "review_project_id", "proposer_principal_id", "proposer_agent_id", "initiated_by_principal_id",
        "operation_name", "operation_version", "proposal_revision", "payload_hash", "change_set", "preview_json",
        "expected_targets_json", "policy_binding_json", "affected_scope_json", "supersedes_id", "request_key", "category",
        "execution_job_id", "legacy_evidence_json"}),
    "apply_receipts": frozenset({"principal_id", "target_namespace", "operation_name", "payload_hash", "change_set", "signoff_id"}),
    "jobs": frozenset({"project_id", "target_namespace", "kind", "principal_id", "initiated_by_principal_id", "arguments_json",
                       "definition_ref_json", "dedupe_key"}),
}


def capture_triggers(table, columns, events=("insert", "update", "delete")):
    """Trigger statements that need ``inbox_changes`` and the SQL function ``inbox_actor()`` of the host."""
    old, new = (f"json_object({','.join(f'{name!r},{side}.{name}' for name in columns.split())})" for side in ("OLD", "NEW"))
    states = {"insert": f"NULL,{new}", "update": f"{old},{new}", "delete": f"{old},NULL"}
    return tuple(f"""CREATE TRIGGER inbox_capture_{table}_{event} AFTER {event.upper()} ON {table}
BEGIN INSERT INTO inbox_changes(source_type,action,actor_id,before_json,after_json)
VALUES('{table}','{event}',inbox_actor(),{states[event]}); END""" for event in events)
