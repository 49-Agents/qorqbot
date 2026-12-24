"""One bounded error/result translation for both transports."""

from contextvars import ContextVar
from dataclasses import replace

from qorqut_operations.contracts import DomainError, OperationResult, new_id
from qorqut_operations.storage.database import REQUEST_TIMING
from starlette.responses import JSONResponse


# For one HTTP request: a call that says why its runtime refuses changes (``backup_notices.refusal``).
PAUSE = ContextVar("pause", default=None)


def http_status(result, *, created=False, statuses=None):
    """``statuses`` is the selected extensions' own ``{error code: HTTP status}`` mapping; core codes are not overridden."""
    if result.status in {"accepted", "signoff_required"}:
        return 202
    if result.status != "error":
        return 201 if created else 200
    code = result.error["code"]
    if code in {"unauthenticated", "invalid_credential", "expired_credential"}:
        return 401
    if code in {"forbidden", "policy_denied", "invalid_origin", "invalid_host", "csrf_required", "session_read_only"}:
        return 403
    if code in {"not_found", "unknown_project"}:
        return 404
    if code in {"invalid_json", "invalid_request"}:
        return 400
    if code == "payload_too_large":
        return 413
    if code == "legacy_chat_retired":
        return 410
    if code in {"revision_conflict", "idempotency_conflict", "stale_signoff", "document_conflict", "artifact_conflict", "duplicate_agent_name", "dispatch_in_progress", "memory_drift", "legacy_plan_conflict", "plan_migrated", "stale_binding", "record_moved", "move_blocked"}:
        return 409
    if code in {"busy", "maintenance", "authority_invalid", "authority_not_ready", "operation_unavailable", "provider_unavailable", "bootstrap_unavailable", "apply_incomplete", "creator_unavailable"}:
        return 503
    if code in {"internal_error", "operation_failed"}:
        return 500
    if statuses and code in statuses:
        return statuses[code]
    # 422 covers request-content outcomes, including validation_error and
    # channel_required (a well-formed write sent to the wrong channel).
    return 422


def _untouched(result):
    """A change refused during a pause, before anything was done for it, says so and why. Without this mark the dashboard
    cannot promise the owner that nothing happened, and it does not."""
    why, timing = PAUSE.get(), REQUEST_TIMING.get()
    if result.error["code"] != "maintenance" or why is None or timing is None or not timing.untouched:
        return result
    details = {**(result.error.get("details") or {}), "nothing_done": True, "pause": why()}
    return replace(result, error={**result.error, "details": details})


def response(result, *, created=False, statuses=None):
    if result.status == "error":
        result = _untouched(result)
    headers = {"Cache-Control": "no-store"}
    if result.status == "error" and result.error.get("retryable"):
        headers["Retry-After"] = "2"
    return JSONResponse(result.to_dict(), status_code=http_status(result, created=created, statuses=statuses), headers=headers)


def failure(error, request_id=None, *, statuses=None):
    if not isinstance(error, DomainError):
        error = DomainError("internal_error", "The request failed; use its correlation ID for diagnosis")
    return response(OperationResult.failure(error, request_id=request_id or new_id()), statuses=statuses)
