from qorqut_operations.contracts import DomainError

__all__ = ["DomainError", "AGENTIC_CODE_MAP", "domain_error_from_agentic"]

# agentic code -> (host code known to qorqut.transport.results.http_status, retryable)
AGENTIC_CODE_MAP = {
    "not_found": ("not_found", False),
    "revision_conflict": ("revision_conflict", True), "stale_revision": ("revision_conflict", True),
    "invalid_request": ("invalid_request", False), "validation_failed": ("validation_error", False),
    **dict.fromkeys(("unavailable", "runtime_unavailable", "lock_timeout"), ("operation_unavailable", True)),
    "internal_error": ("internal_error", False),
}


def domain_error_from_agentic(error):
    """Takes anything with `code`, `message` and `details`, so qorqut-agentic is not imported."""
    original = getattr(error, "code", None) or "internal_error"
    code, retryable = AGENTIC_CODE_MAP.get(original, (f"agentic_{original}", False))
    return DomainError(code, getattr(error, "message", None) or str(error), retryable=retryable,
                       details={**(getattr(error, "details", None) or {}), "agentic_code": original})
