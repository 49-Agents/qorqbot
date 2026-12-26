from qorqut.background.unconfirmed_send import sent_nothing

EXECUTION_STATES = ("not_applicable", "not_started", "applied", "conflicted", "failed", "awaiting_approval", "queued",
                    "dispatched", "completed", "canceled", "reconciliation_required")
SHOWN = {"queued": "approved", "dispatched": "approved", "failed": "failed", "canceled": "cancelled",
         "reconciliation_required": "not_confirmed"}
WORDS = {"applied": "carried out", "conflicted": "outdated, nothing was carried out", "failed": "failed",
         "cancelled": "cancelled, nothing was carried out",
         "not_confirmed": "not confirmed, it may or may not have been carried out and is not repeated"}


def shown_state(signoff):
    """A stored ``applied`` only says the job was queued; this tells what became of it."""
    state = signoff.get("state")
    return SHOWN.get(signoff.get("execution_state"), state) if state == "applied" else state


def outcome_text(row):
    if row["category"] == "input_request" or row["state"] not in ("applied", "conflicted", "failed"):
        return None
    words = WORDS.get(shown_state({"state": row["state"], "execution_state": execution_state(row)}))
    if words is None:
        return None
    reason = (row["error_json"] or (row["execution_json"] or {}).get("error") or {}).get("message")
    return f"{words}: {reason}" if reason and words != WORDS["applied"] else words


def job_state(job):
    if job["state"] == "succeeded":
        return "completed"
    if ((job["error_json"] or {}).get("code") == "external_unconfirmed"
            or (job["result_json"] or {}).get("dispatch_intent") and not sent_nothing(job)):
        return "reconciliation_required"
    return "canceled" if job["state"] == "cancelled" else "failed"


def execution_state(row, uow=None):
    if row["category"] == "input_request":
        return "not_applicable"
    if uow is not None:
        return uow.connection.execute("SELECT " + execution_sql("s") + " FROM signoffs s WHERE s.id=?",
                                      (row["id"],)).fetchone()[0]
    if row["category"] == "internal_change":
        if (state := row["state"]) != "applied":
            return state if state in {"conflicted", "failed"} else "not_started"
        if recorded := (row.get("execution_json") or {}).get("state"):
            return recorded
        data = (row.get("apply_result_json") or {}).get("data")
        return "queued" if isinstance(data, dict) and data.get("job_id") is not None else "applied"
    if recorded := row["execution_json"].get("state"):
        return recorded
    if row["superseded_by_id"] or row["state"] == "rejected":
        return "canceled"
    return {"pending": "awaiting_approval", "approved": "not_started", "applied": "queued",
            "conflicted": "conflicted", "failed": "failed"}[row["state"]]


def execution_sql(alias):
    if alias != "s":
        raise ValueError("Unsupported SQL alias")
    return """(CASE WHEN s.category = 'input_request' THEN 'not_applicable' WHEN s.category = 'internal_change' THEN
        CASE
            WHEN s.state = 'applied' THEN COALESCE(
                json_extract(s.execution_json, '$.state'),
                CASE WHEN json_extract(s.apply_result_json, '$.data.job_id') IS NOT NULL
                     THEN 'queued' ELSE 'applied' END)
            WHEN s.state IN ('conflicted','failed') THEN s.state
            ELSE 'not_started' END
        WHEN json_extract(s.execution_json, '$.state') IS NOT NULL THEN
            CASE WHEN json_extract(s.execution_json, '$.state') = 'dispatched' AND EXISTS (
                SELECT 1 FROM jobs j WHERE j.id=json_extract(s.execution_json, '$.reconcile_job_id')
                    AND j.project_id IS s.review_project_id AND j.state IN ('failed','cancelled'))
            THEN 'reconciliation_required' ELSE json_extract(s.execution_json, '$.state') END
        WHEN s.superseded_by_id IS NOT NULL OR s.state = 'rejected' THEN 'canceled'
        WHEN s.state = 'pending' THEN 'awaiting_approval'
        WHEN s.state = 'approved' THEN 'not_started'
        WHEN s.state = 'applied' THEN COALESCE((SELECT CASE
            WHEN json_extract(j.result_json, '$.dispatch_intent') IS NOT NULL THEN 'reconciliation_required'
            WHEN j.state = 'failed' THEN 'failed'
            WHEN j.state = 'cancelled' THEN 'canceled' ELSE 'queued' END
            FROM jobs j WHERE j.id=s.execution_job_id AND j.project_id IS s.review_project_id), 'queued')
        ELSE s.state END)"""
