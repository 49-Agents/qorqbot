import json

from qorqut_operations.contracts import new_id, plain

# The last four states only occur on historical procedural records.
STATES = ("open", "accepted", "in-progress", "implemented", "rejected", "rejected-in-work")
_HISTORY = ("revision", "state", "decision", "scope", "bucket", "tag", "text", "agent_note", "targets", "outcome", "filing",
            "reconciled_into", "reconciliations", "reconciliation_reviewed", "superseded_by", "supersession")


def record_history(builder, candidate_id, before, after):
    identity = new_id()
    before, after = ({key: plain(item.get(key)) for key in _HISTORY} for item in (before, after))
    builder.record("learning_history", identity, None, {
        "id": identity, "candidate_id": candidate_id, "event": builder.operation, "actor_id": builder.ctx.principal_id,
        "before_json": before, "after_json": after, "created_at": builder.at})


def _recorded(uow, project_id, candidate_id, path, limit=1):
    """The newest history rows that hold something at ``path`` of their later state, as ``value``."""
    held = f"json_extract(after_json, '$.{path}')"
    return uow.connection.execute(
        f"SELECT id, created_at, {held} AS value, json_extract(after_json, '$.decision.note') AS note FROM learning_history "
        f"WHERE project_id IS ? AND candidate_id = ? AND {held} IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (project_id, candidate_id, limit)).fetchall()


def reasoning_projection(uow, project_id, item):
    """The owner's reasoning, the agent's rationale and the historical work reasoning, each under its own key. A note that no
    record names a source for is marked unattributed, never taken for the owner's."""
    shown, decision, scope = {}, item.get("decision") or {}, (uow, project_id, item["id"])
    if note := decision.get("note"):
        source = next((row["value"] for row in _recorded(*scope, "decision.reasoning_source") if row["note"] == note), None)
        shown["reasoning"] = {"text": note, "source": source or "legacy_feedback_unattributed", "actor_id": decision.get("actor"),
                              "at": decision.get("created")}
    for row in _recorded(*scope, "decision.agent_rationale"):
        shown["agent_rationale"] = {"text": row["value"], "source": "agent_rationale", "history_id": row["id"], "at": row["created_at"]}
    if item.get("state") in ("implemented", "rejected-in-work") and item.get("agent_note"):
        shown["outcome_reasoning"] = {"text": item["agent_note"], "source": "agent_work_explanation", "state": item["state"]}
    if work := _recorded(*scope, "work_reasoning", 21):
        shown["work_reasoning"] = [{**json.loads(row["value"]), "history_id": row["id"], "at": row["created_at"]} for row in work[:20]]
        if len(work) > 20:
            shown["work_reasoning_complete"] = False
    return shown
