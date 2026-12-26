from contextvars import ContextVar
from dataclasses import replace

from qorqut_operations.contracts import DomainError, OperationResult, new_id
from qorqut_operations.storage.database import REQUEST_TIMING
from starlette.responses import JSONResponse

# Set per HTTP request to a callable that says why the runtime refuses changes.
PAUSE = ContextVar("pause", default=None)

STATUS_CODES = {
    400: "invalid_json invalid_request",
    401: "unauthenticated invalid_credential expired_credential",
    403: "forbidden policy_denied invalid_origin invalid_host csrf_required session_read_only",
    404: "not_found unknown_project",
    409: "revision_conflict idempotency_conflict stale_signoff document_conflict artifact_conflict duplicate_agent_name "
         "dispatch_in_progress memory_drift legacy_plan_conflict plan_migrated stale_binding record_moved move_blocked",
    410: "legacy_chat_retired",
    413: "payload_too_large",
    500: "internal_error operation_failed",
    503: "busy maintenance authority_invalid authority_not_ready operation_unavailable provider_unavailable "
         "bootstrap_unavailable apply_incomplete creator_unavailable",
}
ERROR_STATUS = {code: status for status, codes in STATUS_CODES.items() for code in codes.split()}


def http_status(result, *, created=False, statuses=None):
    """``statuses`` maps extension error codes to HTTP statuses; it cannot override a core code."""
    if result.status == "error":
        return {**(statuses or {}), **ERROR_STATUS}.get(result.error["code"], 422)
    if result.status in ("accepted", "signoff_required"):
        return 202
    return 201 if created else 200


def response(result, *, created=False, statuses=None):
    headers = {"Cache-Control": "no-store"}
    if result.status == "error":
        error, why, timing = result.error, PAUSE.get(), REQUEST_TIMING.get()
        if error["code"] == "maintenance" and why is not None and timing is not None and timing.untouched:
            # The dashboard promises the owner that nothing happened only on this mark.
            details = {**(error.get("details") or {}), "nothing_done": True, "pause": why()}
            result = replace(result, error={**error, "details": details})
        if error.get("retryable"):
            headers["Retry-After"] = "2"
    return JSONResponse(result.to_dict(), http_status(result, created=created, statuses=statuses), headers)


def failure(error, request_id=None, *, statuses=None):
    if not isinstance(error, DomainError):
        error = DomainError("internal_error", "The request failed; use its correlation ID for diagnosis")
    return response(OperationResult.failure(error, request_id=request_id or new_id()), statuses=statuses)
