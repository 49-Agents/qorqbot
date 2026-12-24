"""Small, ordered MCP outcome indexes. Never change dispatch, receipts or the meaning of isError."""

from qorqut_operations.contracts import DomainError

from .mcp_presentation import select, serialize

# Error text has been observed clipped around 10k, even when similar successes fit.
BATCH_ERROR_BUDGET = 9_500
_BROWSER_CAUTION = "The command may have affected the page. Inspect the page before repeating the command."


def uncertain_effect():
    return DomainError("internal_error", "The operation may have applied without returning a receipt. "
                       "Verify its effect before repeating it.", details={"effect_uncertain": True})


def browser_command(value):
    """Expose a stopped/failed command before its potentially long stdout, without turning a status read into an error."""
    data = value.get("data")
    error = value.get("error") or {}
    if value.get("status") == "error":
        reason = error.get("code")
        if reason in {"browser_timeout", "browser_reconcile"} or (error.get("details") or {}).get("effect_uncertain") is True:
            # The action may already have reached the page, including an older durable intent without a result.
            caution = (_BROWSER_CAUTION if reason != "browser_reconcile"
                       else "Inspect the page and reconcile the existing action before repeating the command.")
            return {"browser_outcome": {"status": "uncertain", "reason": reason, "caution": caution}, **value}
        return value
    if value.get("status") != "ok" or not isinstance(data, dict):
        return value
    action, stop, exit_code = data.get("action") or {}, data.get("stopped") or {}, data.get("exit_code")
    state = action.get("state") if isinstance(action, dict) else None
    if (data.get("outcome") == "uncertain" or stop.get("reason") == "browser_timeout"
            or stop.get("effect_uncertain") is True):
        state = "uncertain"
    elif state not in ("uncertain", "pending", "running", "reconciled"):
        if not (stop or exit_code or state == "failed"):
            return value
        state = "failed"
    outcome = {"status": state, **select(stop, ("reason", "index", "not_run"))}
    if state == "uncertain":
        outcome["caution"] = _BROWSER_CAUTION
    if exit_code:
        outcome.update(reason=stop.get("reason", "exit_code"), exit_code=exit_code)
    return {"browser_outcome": outcome, **value}


def _status(row):
    result = row.get("result", {})
    status = result.get("status")
    error = row.get("error") or result.get("error") or {}
    browser = result.get("browser_outcome", {})
    if row["state"] == "not_executed":
        status = "not_run"
    elif status == "ok":
        status = browser.get("status", "succeeded")
    elif status == "error":
        details = error.get("details") or {}
        status = "uncertain" if browser.get("status") == "uncertain" or details.get("effect_uncertain") is True else "failed"
    answer = {"id": row["id"], "status": status}
    data = result.get("data")
    if row.get("operation") == "inbox_acknowledge" and status == "succeeded" and isinstance(data, dict):
        counts = {key: len(data[key]) if isinstance(data.get(key), list) else 0
                  for key in ("acknowledged", "still_pending", "unavailable")}
        answer["inbox_counts"] = counts
        if counts["still_pending"] or counts["unavailable"]:
            answer["status"] = "incomplete"
    code = error.get("code") or browser.get("reason") or row.get("reason")
    if code:
        # A plugin's unbounded diagnostic must not crowd another label out of the index.
        answer["error_code"] = (code if isinstance(code, str) and len(serialize(code)) <= 66 else "see_full_error")
    return answer


def batch_index(wire):
    """Only operations_batch reaches this function. Envelope refusals have no executed result rows."""
    rows = wire.get("data", {}).get("results")
    if not rows:
        return wire
    return {"operation_statuses": [_status(row) for row in rows], **wire}


def _has_timeline(row):
    data = row.get("result", {}).get("data")
    return row.get("operation") == "tasks_get" and isinstance(data, dict) and bool(data.get("timeline"))


def _receipt(row):
    """Keep identifiers for a large result. The full wire row remains in structuredContent."""
    result = row.get("result")
    if not result:
        return {**select(row, ("id", "operation", "state", "reason")), "detail_omitted": True}
    kept = select(result, ("status", "request_id", "browser_outcome"))
    if isinstance(result.get("error"), dict):
        error = result["error"]
        kept["error"] = select(error, ("code", "retryable", "current_revision"))
        message = error.get("message")
        if isinstance(message, str):
            kept["error"]["message"] = message if len(message) <= 300 else message[:300] + "…"
    for key in ("job", "signoff"):
        if isinstance(result.get(key), dict):
            kept[key] = select(result[key], ("id", "revision", "state", "status"))
    data = result.get("data")
    if isinstance(data, dict):
        receipt = select(data, ("id", "revision", "task_id", "signoff_id", "submission_id", "message_id", "job_id"))
        for key in ("task", "signoff", "submission", "message", "outcome", "action"):
            if isinstance(data.get(key), dict):
                receipt[key] = select(data[key], ("id", "revision", "state", "status", "event_id", "action_id"))
        if receipt:
            kept["data"] = receipt
    return {**row, "result": kept, "detail_omitted": True,
            **({"timeline_omitted": True} if _has_timeline(row) else {})}


def compact_error(wire):
    """Fit a valid JSON preview under the error-text limit without dropping a row or cutting bytes mid-value.

    Called only for oversized, already indexed batch errors, after the private MCP image payloads were stripped.
    Reduce the biggest entries first, so a large read cannot swallow the receipts of later writes.
    """
    rows = list(wire["data"]["results"])
    note = "Full batch in structuredContent. Verify missing details; do not repeat writes."
    if any(row["status"] == "uncertain" for row in wire["operation_statuses"]):
        note += " For unclear browser actions inspect the page, and for unclear writes verify the effect before any same-key retry."
    if any(map(_has_timeline, rows)):
        note += (" For rows marked timeline_omitted, use timeline_get for the Task and its ancestor Tasks and Projects; "
                 "repeating tasks_get may report unchanged.")
    preview = {**wire, "data": {**wire["data"], "results": rows},
               "result_cut": {"note": note}}
    size = len(serialize(preview))
    # Prefer receipts over repeating long operation names. Even for 20 maximum-length labels,
    # keep every outcome and its correlation ID if the receipt itself cannot fit.
    def without_name(row):
        return {**{key: value for key, value in row.items() if key != "operation"}, "detail_omitted": True}

    def minimal(row):
        kept = select(row, ("id", "state", "reason", "timeline_omitted"))
        if "result" in row:
            kept["result"] = select(row["result"], ("status", "request_id"))
            if _has_timeline(row):
                kept["timeline_omitted"] = True
        return {**kept, "detail_omitted": True}

    for project in (_receipt, without_name, minimal):
        lengths = [len(serialize(row)) for row in rows]
        for index in sorted(range(len(rows)), key=lengths.__getitem__, reverse=True):
            smaller = project(rows[index])
            saved = lengths[index] - len(serialize(smaller))
            if saved > 0:
                rows[index] = smaller
                size -= saved
                if size <= BATCH_ERROR_BUDGET:
                    return serialize(preview)
    return serialize(preview)
