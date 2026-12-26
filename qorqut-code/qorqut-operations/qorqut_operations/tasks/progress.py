"""The ``evidence`` of ``tasks_update``: one ``tasks_outcome_report`` for each entry, in the transaction of the update. It settles and
reopens nothing and leaves a blocker as it is. An entry that is refused does not stop the others."""

from __future__ import annotations

from qorqut_operations.application.plans import IDENTITY, UUID, schema, timestamp
from qorqut_operations.contracts import DomainError
from qorqut_operations.errors import require
from qorqut_operations.inbox.intake_ledger import IntakeLedger
from qorqut_operations.records import public_ids
from .models import normalize_snooze
from .outcomes import REPORT, SAME_REVISION, SETTLED, WHEN, read_items

LABEL = "worker_reported"
NOT_FOUND = "not_found: no such outcome on this Task"
EVIDENCE = {
    "type": "array", "minItems": 1, "maxItems": 100, "description": (
        "Progress on required outcomes: what proves each one, recorded as worker-reported. It verifies and closes nothing. next_actor_id "
        "and next_check_at keep their stored values when left out."),
    "items": schema({"outcome_id": UUID, "evidence": schema({"kind": {"enum": ["receipt", "reply", "outcome", "action"]}, "id": IDENTITY},
                                                            ("kind", "id")),
                     "next_actor_id": UUID, "next_check_at": WHEN}, ("outcome_id", "evidence"))}
# The parts of the answer, with what each tells of an entry.
PARTS = {"saved": "id", "missing": "fields", "conflicts": "reason"}


def require_proof_check(tasks):
    require(tasks.ports.proof is not None, "This installation has no proof check, so evidence cannot be recorded", "operation_unavailable")


def record(tasks, ctx, task_id, entries, uow):
    receipt = {part: [] for part in PARTS}
    for entry in entries:
        outcome = uow.repository("task_outcomes").get(entry["outcome_id"])
        shown = _shown(uow, entry["outcome_id"], outcome)
        part, detail = _entry(tasks, ctx, task_id, outcome, entry, uow)
        receipt[part].append({"outcome": shown, "kind": "result", PARTS[part]: detail})
    return {"schema_version": 2, "remaining": [], **receipt, "event_state": _event_state(read_items(uow, task_id))}


def _shown(uow, outcome_id, outcome):
    """The public id that the answer names the outcome by. One that names nothing is given back only when it has the public form."""
    if outcome is None and public_ids.is_public(outcome_id):
        return outcome_id
    name = (public_ids.public_for if outcome else public_ids.registered)(uow.connection, outcome_id)
    require(name is not None, NOT_FOUND, "not_found")
    return name


def _entry(tasks, ctx, task_id, outcome, entry, uow):
    """The part of the answer that the entry goes to, and what it says there."""
    if outcome is None or outcome["task_id"] != task_id:
        return "conflicts", NOT_FOUND
    kind, identity = entry["evidence"]["kind"], entry["evidence"]["id"]
    if kind != "receipt":  # the proof check resolves the public id of a receipt itself
        identity = (public_ids.resolve(uow.connection, identity) or (None, identity))[1]
    reference = f"{kind}:{identity}"
    evidence = uow.connection.execute(
        "SELECT id FROM task_outcome_evidence WHERE outcome_id=? AND reference=? AND label=? ORDER BY rowid DESC LIMIT 1",
        (outcome["id"], reference, LABEL)).fetchone()
    # A repeat stays saved, also when the outcome was settled since.
    evidence = evidence[0] if evidence and _unchanged(tasks, outcome, entry) else None
    if evidence is None:
        if outcome["state"] in SETTLED:
            return "conflicts", "The outcome is already settled"
        followup, wrong = _followup(tasks, ctx, outcome, entry, uow)
        if (kind, identity) == ("outcome", outcome["id"]):
            lacking = ["evidence"]
        else:
            lacking = tasks.ports.proof.lacking(ctx, kind, identity, uow, task_id=task_id,
                                                not_before=_owner_input_time(outcome["source_ref"], uow) or outcome["created_at"])
        if lacking or wrong:
            return "missing", [*lacking, *wrong]
        shown = tasks.application._compose(ctx, REPORT, {
            "scope": "project" if ctx.project_id else "global", "task_id": task_id, "outcome_id": outcome["id"],
            SAME_REVISION: outcome["revision"], "evidence_key": outcome["evidence_key"], "reference": reference, "label": LABEL, **followup,
            **({"blocker": outcome["blocker"]} if outcome["state"] == "blocked" else {})}, uow, only_records="Evidence is only a record",
            needs_approval="Recording evidence requires approval under the current Task policy")
        evidence = next(row["evidence_id"] for row in shown["task"]["outcomes"] if row["id"] == outcome["id"])
    return "saved", public_ids.public_for(uow.connection, evidence) or evidence


def _checked(tasks, when, stored=None):
    """The next check time as it would be stored, or None when it cannot be used."""
    try:
        return normalize_snooze(when, timestamp(tasks.clock), stored)
    except DomainError:
        return None


def _unchanged(tasks, outcome, entry):
    """Whether the entry asks for no other next actor or check time than the stored ones."""
    when, stored = entry.get("next_check_at"), outcome["next_check_at"]
    return (entry.get("next_actor_id") in (None, outcome["next_actor_id"])
            and (when is None or stored is not None and _checked(tasks, when, stored) == stored))


def _followup(tasks, ctx, outcome, entry, uow):
    """Who acts next and when, given or else stored, and the names of those that cannot be used, as a stored time that has passed."""
    chosen, wrong = {name: entry.get(name) or outcome[name] for name in ("next_actor_id", "next_check_at")}, []
    try:
        tasks.assignee(ctx, chosen["next_actor_id"], uow)
    except DomainError:
        wrong.append("next_actor_id")
    return chosen, wrong + ["next_check_at"] * (_checked(tasks, chosen["next_check_at"]) is None)


def _owner_input_time(source_ref, uow):
    """When the owner's input that ``source_ref`` names arrived, or None."""
    head, _, rest = source_ref.partition(":")
    source_id, clause, _ = rest.rpartition("#clause:")
    if clause and head == "signoff-submission":
        row = uow.connection.execute("SELECT created_at AS input_at FROM signoff_submissions WHERE id=?", (source_id,)).fetchone()
    else:
        row = clause and head in ("owner-note", "owner-thread", "owner-chat") and IntakeLedger(uow).get((head.replace("-", "_"), source_id))
    return row["input_at"] if row else None


def _event_state(outcomes):
    states = [row["state"] for row in outcomes]
    settled = [state for state in states if state in SETTLED]
    if states and len(settled) == len(states):
        return "handled"
    if "blocked" in states:
        return "blocked"
    return "partial" if settled or any(row["evidence_id"] for row in outcomes) else "open"
