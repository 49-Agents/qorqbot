"""Reopens a clause of the owner's input when what it waits for ends. The entry becomes a ``reopened`` marker that keeps it under
``was``, and one event without an actor tells whoever handles the input, also the agent whose own write ended the target. An entry
that has its own ``outcome_id`` stays as it is when the target ended well."""

import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.inbox.intake_ledger import LEDGER_EVENT, IntakeLedger

REOPENED = "reopened"
EVENT_TYPE = "dependency_ended"
SUMMARY = "Something this input was waiting on has ended. The input needs attention."
# By type and final state, whether that is a good end. Every other type is an outcome.
ENDS = {"signoff": {"answered": True, "applied": True, **dict.fromkeys(("cancelled", "rejected", "conflicted", "failed"), False)},
        "task": {"done": True, "cancelled": False}}
OUTCOME_ENDS = {"satisfied": True, "waived": False}
_WAITING = ("EXISTS (SELECT 1 FROM json_each(dispositions_json) d WHERE json_extract(d.value,'$.kind')='waiting' "
            "AND json_extract(d.value,'$.ref.type')=? AND json_extract(d.value,'$.ref.id') IN (SELECT value FROM json_each(?)))")


def end_of(ref_type, row):
    """Whether the target ended well, or None before its end. ``row`` is None for a deleted one."""
    if row is None:
        return False
    if ref_type == "signoff" and row["superseded_by_id"]:
        return None  # the last of the chain is judged
    good = ENDS.get(ref_type, OUTCOME_ENDS).get(row["status" if ref_type == "task" else "state"])
    return False if good is None and ref_type == "task" and row.get("archived") else good


def note_write(uow, ref_type, ref_id, before, after):
    """For each write of a target; only the first end counts."""
    good = end_of(ref_type, after)
    if good is not None and end_of(ref_type, before) is None:
        dependency_ended(uow, ref_type=ref_type, ref_id=ref_id, good=good, actor_id=None)


def dependency_ended(uow, *, ref_type, ref_id, good, actor_id):
    """Returns ``(input id, clause id)`` of every clause it reopened."""
    uow.require_write()
    tables = uow.database.assembly.tables
    if "signoff_submission_state" not in tables:
        return []
    targets = [ref_id]
    if ref_type == "signoff":
        # A clause may wait on any earlier Signoff that this one replaced. UNION ends a loop in the data.
        targets = [row[0] for row in uow.connection.execute(
            "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT s.supersedes_id FROM signoffs s JOIN chain c ON s.id=c.id "
            "WHERE s.supersedes_id IS NOT NULL) SELECT id FROM chain", (ref_id,))]
    ended_at, reopened = utc_now(), []

    def ends(entry):
        ref = entry.get("ref") or {}
        return (entry["kind"] == "waiting" and ref.get("type") == ref_type and ref.get("id") in targets
                and not (good and entry.get("outcome_id")))

    def waiting(columns, table):
        return uow.connection.execute(f"SELECT {columns} FROM {table} WHERE {_WAITING} ORDER BY {columns}",
                                      (ref_type, json.dumps(targets))).fetchall()

    for row in waiting("submission_id,status,event_id,dispositions_json", "signoff_submission_state"):
        reopened += _reopen_submission(uow, row, ends, ended_at)
    for source in waiting("source_kind,source_id", "intake_ledger") if "intake_ledger" in tables else ():
        reopened += reopen_message(uow, IntakeLedger(uow).get(source), ends, ended_at)
    return reopened


def _marked(entries, ends, ended_at):
    """The entries with a marker for each that ``ends`` picks, and the ids of those clauses."""
    marked, clauses = [], []
    for entry in entries or ():
        if ends(entry):
            clauses.append(entry["clause_id"])
            entry = {"clause_id": entry["clause_id"], "kind": REOPENED, "was": entry, "ended_at": ended_at}
        marked.append(entry)
    return marked, clauses


def reopen_message(uow, row, ends, ended_at, *, event_type=EVENT_TYPE, summary=SUMMARY):
    """The same for a row of the intake ledger, whatever the reason: ``ends(entry)`` picks the entries."""
    entries, clauses = _marked(row["dispositions_json"], ends, ended_at)
    if clauses:
        IntakeLedger(uow).save(row, {"handled_at": None, "dispositions_json": entries}, row["revision"])
        coordinator = uow.repository("installation").get("service")["management_coordinator_id"]
        emit_event(uow, project_id=None, source_type=LEDGER_EVENT, source_id=row["source_id"], source_revision=None, actor_id=None,
                   event_type=event_type, summary=summary, required=[coordinator] if coordinator else [])
    return [(row["source_id"], clause) for clause in clauses]


def _reopen_submission(uow, row, ends, ended_at):
    identity = row["submission_id"]
    entries, clauses = _marked(json.loads(row["dispositions_json"]), ends, ended_at)
    if not clauses:
        return []
    again = "status='pending',handled_at=NULL,claimed_by=NULL,lease_until=NULL,blocker=NULL," if row["status"] == "handled" else ""
    uow.connection.execute(f"UPDATE signoff_submission_state SET {again}dispositions_json=? WHERE submission_id=?",
                           (json.dumps(entries), identity))
    source = uow.connection.execute(
        "SELECT e.project_id,s.id,s.status_revision FROM inbox_events e, signoff_submissions u JOIN signoffs s ON s.id=u.signoff_id "
        "WHERE e.id=? AND u.id=?", (row["event_id"], identity)).fetchone()
    if source is not None:
        told = [agent for agent, in uow.connection.execute("SELECT agent_id FROM inbox_deliveries WHERE event_id=?", (row["event_id"],))]
        emit_event(uow, project_id=source["project_id"], source_type="signoffs", source_id=source["id"],
                   source_revision=source["status_revision"], actor_id=None, event_type=EVENT_TYPE, summary=SUMMARY, required=told)
    return [(identity, clause) for clause in clauses]
