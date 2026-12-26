from qorqut.signoffs.mail_state import look_up, sent_id

from .operations import PROGRAM, SENDING, canonical

STAGES = {"pending": "awaiting_approval", "approved": "approved", "applied": "approved", "rejected": "cancelled"}


def gmail_outcome(row, uow, *, detail=False):
    if canonical(row["operation_name"]) not in SENDING:
        return None
    result = {"kind": "account_email", "stage": STAGES.get(row["state"], "failed"), "provider_submission_accepted": False}
    job_id = ((row.get("apply_result_json") or {}).get("data") or {}).get("job_id")
    job = uow.repository("jobs", project_id=None).get(job_id) if job_id else None
    if not job or job["kind"] != PROGRAM:
        return result
    data = job.get("result_json") or {}
    error = job.get("error_json") or {}
    receipt = (data.get("data") or {}).get("receipt") or {}
    state, intent = job["state"], data.get("dispatch_intent")
    if state == "succeeded" and receipt.get("state") == "completed" and receipt.get("request_id") == job_id:
        stage = "submitted"
    elif state == "failed":
        unsure = error.get("code") == "external_unconfirmed" or (
            intent and (data.get("external_receipt") or {}).get("state") != "failed")
        stage = "unconfirmed" if unsure else "failed"
    elif state in {"cancelled", "cancel_requested"}:
        stage = "unconfirmed" if intent else "cancelled"
    else:
        stage = "reconciling" if intent else "queued" if state == "queued" else "running"
    result.update(stage=stage, provider_submission_accepted=stage == "submitted")
    if stage == "submitted" and sent_id(receipt):
        result["sent_id"] = sent_id(receipt)
    elif stage == "unconfirmed":
        result.update(job_id=job_id, look_up=look_up("google_gmail"))
    if error.get("code"):
        result["error"] = {"code": error["code"], "retryable": bool(error.get("retryable"))}
    return result
