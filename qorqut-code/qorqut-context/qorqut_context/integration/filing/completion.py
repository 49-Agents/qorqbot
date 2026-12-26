from __future__ import annotations

import json

from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.storage.repositories import decode_row

from ..queue.queue import TERMINAL_STATES, insert, pending_control, require, stored_input, update
from .admission import versions
from .outcomes import discard_reason, dumps, find_filing, find_receipt
from .sources import require_driver

STOPPED_JOB_STATES = ("cancel_requested", "cancelled")
ERROR_MESSAGE_LIMIT = 500


def find_job(uow, job_id):
    return decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def _same_program(job, bound):
    return ((job["project_id"], job["kind"], job["principal_id"], (job["definition_ref_json"] or {}).get("digest"))
            == (bound["project_id"], bound["program_id"], bound["worker_id"], bound["definition_digest"]))


def authorize(uow, ctx, receipt_id: str) -> dict:
    require(ctx.source == "worker" and ctx.principal_kind == "system" and ctx.job_id is not None,
            "A Context completion applies only through a claimed registered job", "forbidden")
    stored = find_receipt(uow, "id", receipt_id)
    require(stored, "Context completion receipt does not exist", "not_found")
    bound, job = find_filing(uow, "id", stored["filing_id"]), find_job(uow, ctx.job_id)
    require(bound and job and bound["job_id"] == stored["job_id"] == ctx.job_id,
            "This completion receipt belongs to another job", "forbidden")
    require(_same_program(job, bound) and job["principal_id"] == ctx.principal_id
            and job["initiated_by_principal_id"] == ctx.initiated_by_principal_id
            and job["definition_ref_json"].get("version") == bound["program_version"],
            "The job or its frozen program definition no longer matches this filing", "forbidden")
    require(job["state"] in ("running", "applying", "waiting_signoff"),
            "Only a running, applying or waiting claimed job can apply its completion", "forbidden")
    require(uow.connection.execute(
        "SELECT 1 FROM principals WHERE id=:worker AND kind='system' AND active AND (:project IS NULL OR EXISTS "
        "(SELECT 1 FROM projects WHERE id=:project AND archived_at IS NULL))",
        {"worker": ctx.principal_id, "project": bound["project_id"]}).fetchone(),
        "The registered worker is not active for this scope", "forbidden")
    return {"receipt": stored, "filing": bound}


def applied_marker(builder, uow, stored: dict, application: dict) -> None:
    require(stored["state"] != "applied", "This completion was already applied", "invalid_transition")
    before = uow.repository("context_completions", project_id=stored["project_id"]).get(stored["id"], required=True)
    builder.record("context_completions", stored["id"], before,
                   {"state": "applied", "application_json": application, "resolved_at": builder.at},
                   project_id=stored["project_id"], label="Context completion")


def _set_state(uow, stored, state, application):
    uow.connection.execute("UPDATE context_completions SET state=?, application_json=?, revision=revision+1 WHERE id=?",
                           (state, application, stored["id"]))
    return [find_receipt(uow, "id", stored["id"])]


def unapplied(uow) -> list[str]:
    return [row[0] for row in uow.connection.execute(
        "SELECT id FROM context_completions WHERE state != 'applied' ORDER BY created_at, id")]


def verify_pending(uow, *, driver_id: str, programs, receipt_id: str) -> list[dict]:
    """Mark a pending receipt that its job can never apply as a ``conflict``, or a ``binding_changed`` one that matches
    again as pending. Returns the receipt if it changed."""
    require_driver(uow, driver_id)
    stored = find_receipt(uow, "id", receipt_id)
    bound = find_filing(uow, "id", stored["filing_id"])
    job, current = find_job(uow, bound["job_id"]), programs.get(bound["program_id"])
    code, reason = "binding_changed", None
    if job is None:
        reason = "The bound job no longer exists"
    elif job["state"] in STOPPED_JOB_STATES:
        code, reason = "job_cancelled", "The bound job was cancelled, so this completion cannot be applied by it"
    elif current is None or current["digest"] != bound["definition_digest"]:
        reason = ("The registered program definition changed since this filing was accepted; its job cannot apply the "
                  "completion")
    elif not _same_program(job, bound):
        reason = "The bound job no longer matches the filing"
    if reason and stored["state"] == "pending":
        return _set_state(uow, stored, "conflict", dumps({"code": code, "message": reason, "at": utc_now()}))
    if not reason and stored["state"] == "conflict" and stored["application_json"].get("code") == code:
        return _set_state(uow, stored, "pending", None)
    return []


def source_current(uow, bound, current_digest) -> bool:
    """Whether the filing's version is the latest one and still the source's content (None: the source is gone)."""
    return current_digest == bound["source_digest"] and bound["source_revision"] == uow.connection.execute(
        "SELECT MAX(source_revision) FROM context_source_versions WHERE source_kind=? AND source_id=?",
        (bound["source_kind"], bound["source_id"])).fetchone()[0]


def _error(row, stored, job):
    if stored and stored["state"] == "conflict":
        return stored["application_json"]["code"], stored["application_json"]["message"]
    if row["state"] in ("blocked", "discard_requested") and row["error_json"]:
        error = json.loads(row["error_json"])
        return error.get("code", "blocked"), str(error.get("message", ""))[:ERROR_MESSAGE_LIMIT]
    if row["state"] == "discarded":
        return "discarded", discard_reason(json.loads(row["result_json"] or "{}"), "outcome")[:ERROR_MESSAGE_LIMIT]
    if job and job["state"] in STOPPED_JOB_STATES and not (stored and stored["state"] == "applied"):
        return "job_" + job["state"], "The registered job was stopped before this filing was completed"
    return None


def describe(uow, bound, *, current_digest) -> dict:
    require(bound, "Context filing does not exist", "not_found")
    row, stored = stored_input(uow, bound["input_id"]), find_receipt(uow, "filing_id", bound["id"])
    state, error = row["state"], _error(row, stored, find_job(uow, bound["job_id"]))
    return {"filing_id": bound["id"], "source_revision": bound["source_revision"], "input_id": bound["input_id"],
            "job_id": bound["job_id"], "state": state,
            "published_commit": json.loads(row["result_json"])["published_commit"] if state == "published" else None,
            "completion_state": stored and stored["state"], "source_current": source_current(uow, bound, current_digest),
            "error": error and dict(zip(("code", "message"), error)),
            "queue_position": None if state in TERMINAL_STATES else uow.connection.execute(
                "SELECT count(*) FROM context_inputs WHERE sequence < ? AND state NOT IN ('published','discarded')",
                (row["sequence"],)).fetchone()[0]}


def applicable(uow, kind: str, source_id: str, current_digest) -> dict:
    accepted = versions(uow, kind, source_id)
    if accepted and accepted[-1]["source_digest"] == current_digest:
        return describe(uow, find_filing(uow, "id", accepted[-1]["filing_id"]), current_digest=current_digest)
    return {**dict.fromkeys(("filing_id", "source_revision", "input_id", "job_id", "state", "published_commit",
                             "completion_state", "source_current", "error", "queue_position")), "state": "unfiled"}


def reconcile_stopped(uow, *, driver_id: str, outcomes) -> list[dict]:
    """Discard unstarted inputs of cancelled jobs at once and request the discard of blocked ones, which supersedes a
    pending retry. The driver itself resolves processing inputs and discards already pending."""
    require_driver(uow, driver_id)
    handled = []
    for row in uow.connection.execute(
            "SELECT i.*, f.id AS filing_id, f.job_id, j.state AS job_state, j.error_json AS job_error FROM context_inputs i "
            "JOIN context_filings f ON f.input_id = i.id JOIN jobs j ON j.id = f.job_id WHERE i.state IN ('queued','blocked') "
            "AND j.state IN ('cancel_requested','cancelled') ORDER BY i.sequence").fetchall():
        input_id, pending, blocked = row["id"], pending_control(uow, row["id"]), row["state"] == "blocked"
        if not (pending is None or pending["intent"] == "retry") if blocked else (
                pending or row["attempt"] or row["context_event_id"] is not None):
            continue
        evidence = {"reason": "job_cancelled", "job_id": row["job_id"], "job_state": row["job_state"],
                    "job_error": row["job_error"] and json.loads(row["job_error"]), "requested_by": driver_id}
        at, control_id = utc_now(), new_id()
        if pending:
            update(uow, "context_input_controls", {"status": "rejected", "resolved_at": at, "result_json": dumps({
                "outcome": "superseded_by_cancellation", "superseded_by": control_id, "request_evidence": evidence})},
                id=pending["id"])
        result = dumps({"request_evidence": evidence} if blocked else
                       {"outcome": "discarded", **evidence, "mechanical": False})
        insert(uow, "context_input_controls", id=control_id, project_id=row["project_id"], input_id=input_id,
               intent="discard", expected_state=row["state"], requested_by=driver_id, requested_at=at, result_json=result,
               **{"status": "pending"} if blocked else {"status": "applied", "resolved_at": at})
        state = "discard_requested" if blocked else "discarded"
        update(uow, "context_inputs", {"state": state, "result_json": None if blocked else result}, id=input_id)
        if not blocked:
            outcomes.record(uow, dict(stored_input(uow, input_id)))
        handled.append({"input_id": input_id, "filing_id": row["filing_id"], "state": state})
    return handled
