from __future__ import annotations

import json

from qorqut_operations.actions.models import one_line
from qorqut_operations.contracts import utc_now
from qorqut_operations.tasks.schema import CLOSED_STATES
from .files import document_event, file_effects
from .text import SqlDocuments, append_event


def action_event(row, *, operation):
    refs = row.get("refs_json")
    try:
        refs = json.loads(refs) if isinstance(refs, str) else refs
    except ValueError:
        refs = None
    refs = {name: str(value)[:200] for name, value in sorted(refs.items())[:20]} if isinstance(refs, dict) else None
    return {"project_id": row["project_id"], "event_id": f"action:{row['id']}", "kind": "action.recorded", "actor_id": row["recorded_by"],
            "summary": one_line(row["action_text"]), "subject_type": "action", "subject_id": row["id"], "occurred_at": row["occurred_at"],
            "data": {"log_id": row["id"], "refs": refs, "operation": operation}}


def task_event(before, after, *, actor_id, data):
    """None unless the change closes or reopens the Task."""
    closed = after["status"] in CLOSED_STATES
    if closed == (before is not None and before["status"] in CLOSED_STATES):
        return None
    verb = "completed" if closed else "reopened"
    return {"project_id": after["project_id"], "event_id": f"task:{after['id']}:r{after['revision']}:{verb}", "kind": f"task.{verb}",
            "actor_id": actor_id, "summary": f"Task {verb}", "subject_type": "task", "subject_id": after["id"],
            "occurred_at": after["updated_at"], "data": {
                **data, "task_id": after["id"], "status": after["status"], "previous_status": before["status"] if before else None,
                "revision": after["revision"]}}


class RecordHistory:
    """The ``record_applied`` hook. ``facts`` maps each further append-only table to ``event(row, *, operation)``, which gives the
    arguments of ``append_event`` for a new row."""

    def __init__(self, *, sql_documents, facts):
        if not isinstance(sql_documents, SqlDocuments):
            raise TypeError("Record history needs the host's SqlDocuments descriptors")
        facts = dict(facts)
        if not all(map(callable, facts.values())):
            raise TypeError("A fact table is registered with its event callback")
        if "action_logs" in facts:
            raise ValueError("Action log facts are generic and cannot be replaced")
        self.sql_documents, self.facts = sql_documents, {"action_logs": action_event, **facts}
        self.tracked_tables = frozenset({*sql_documents, *self.facts, "documents", "tasks"})

    def record_applied(self, uow, plan, table, before, after, *, actor_id=None):
        """Returns the saved version of a SQL document, or the result of ``append_event``."""
        if table not in self.tracked_tables:
            return None
        connection, operation, actor, row = uow.connection, plan.operation_name, actor_id or plan.principal_id, after or before
        delegated = {"operation": operation, "initiated_by_principal_id": plan.initiated_by_principal_id,
                     "proposer_agent_id": plan.proposer_agent_id}
        if table in self.sql_documents:
            version = self.sql_documents.capture(connection, table, before, after, author=actor, operation=operation)
            if after is None:
                prefix, key, _ = self.sql_documents.descriptors[table]
                subject, history_id = prefix.replace("-", "_"), self.sql_documents.document_id(table, row)
                append_event(connection, row.get("project_id"), f"{history_id}:deleted", f"{subject}.deleted", actor,
                             subject.replace("_", " ").capitalize() + " deleted", subject_type=subject, subject_id=row[key],
                             occurred_at=utc_now(), data={**delegated, "history_document_id": history_id, "revision": row.get("revision")})
            return version
        if table == "documents":
            event = document_event(before, after, actor_id=actor, operation=operation, plan=plan)
            if event and after is not None and row["id"] in file_effects(plan)[0]:
                # ``DocumentReceiptHistory`` tells of it once the file is written.
                uow.history_events[row["id"]] = event
            elif event:
                append_event(connection, **event)
            return None
        if after is None or not row.get("project_id"):
            return None
        if table == "tasks":
            event = task_event(before, after, actor_id=actor, data=delegated)
        else:
            event = self.facts[table](after, operation=operation) if before is None else None
        return append_event(connection, **event) if event else None
