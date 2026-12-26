import logging
import time

from qorqut_operations.application.batches import NAME
from qorqut_operations.contracts import DomainError, OperationResult, new_id

START_BUDGET_SECONDS = 30
logger = logging.getLogger(__name__)


def is_operation(registry, name, wanted):
    try:
        return registry.get(name).name == wanted
    except DomainError:
        return False


def is_task_get(registry, name):
    return is_operation(registry, name, "tasks_get")


def validate_entries(arguments, registry):
    entries = arguments["operations"]

    def refuse_if(found, message):
        if found:
            raise DomainError("validation_error", message)

    refuse_if(len({entry["id"] for entry in entries}) < len(entries), "Batch operation IDs must be unique")
    refuse_if(any(entry["operation"] == NAME for entry in entries), "Nested batches are not supported")
    refuse_if(any(isinstance(entry.get("arguments"), dict) and entry["arguments"].get("response_detail") == "text"
                  for entry in entries),
              "response_detail=text is not available inside a batch; use compact or full")
    if arguments.get("result_detail") == "receipts":
        for entry in entries:
            name = entry["operation"]
            refuse_if(is_task_get(registry, name) and entry["arguments"].get("timeline_detail") == "normal",
                      "Use result_detail=full to read Task timelines in a batch")
            # It marks the updates read, and a receipt would not carry them.
            refuse_if(is_operation(registry, name, "sessions_wait"),
                      "Use result_detail=full to read session updates in a batch")


async def execute(arguments, *, invoke, authorize, registry=None, clock=None):
    clock = clock or time.monotonic
    receipts = arguments.get("result_detail") == "receipts"
    started, results, attempted, stopped_after, stop = clock(), [], 0, None, None

    def out_of_time():
        return clock() - started >= START_BUDGET_SECONDS

    for entry in arguments["operations"]:
        name = entry["operation"]
        row = {"id": entry["id"], "operation": name}
        if stop is None and out_of_time():
            stop = "start_budget_exhausted"
        if stop is None:
            try:
                actor = await authorize()
            except DomainError as exc:
                stop, row["error"] = "authorization_changed", exc.to_dict()
            except Exception:
                request_id = new_id()
                logger.exception("Batch authorization failed: %s", request_id)
                stop, row["error"] = "authorization_failed", {
                    "code": "internal_error", "message": "Authorization could not be checked", "request_id": request_id}
            else:
                if out_of_time():
                    stop = "start_budget_exhausted"
        if stop is not None:
            results.append({**row, "state": "not_executed", "reason": stop})
            continue
        without_timeline = receipts and registry is not None and is_task_get(registry, name)
        try:
            child = entry["arguments"]
            if without_timeline:
                child = {"timeline_detail": "omit"} | child
            result = await invoke(name, child, actor, **({"deliver_context": False} if receipts else {}))
        except Exception:
            # The effect is unknown here: earlier receipts stay, and nothing repeats this call under a fresh key.
            request_id = new_id()
            logger.exception("Batch dispatch failed: %s", request_id)
            result = OperationResult.failure(DomainError(
                "internal_error", "Dispatch failed; the operation may have applied. Verify its effect before retrying "
                "with the same write key.", details={"effect_uncertain": True}), request_id=request_id).to_dict()
            stop, stopped_after = "dispatch_failed", entry["id"]
        if without_timeline and result.get("status") == "ok":
            # A receipt drops the data, so the mark, if the read made one, stands on the row.
            mark = (result.get("data") or {}).get("timeline_omitted")
            if mark:
                row["timeline_omitted"] = mark
        attempted += 1
        results.append({**row, "state": "returned", "result": result})
        if result["status"] != "ok" and arguments.get("on_non_ok", "stop") == "stop":
            stop, stopped_after = "operation_" + result["status"], entry["id"]

    statuses = [row.get("result", {}).get("status") for row in results]
    incomplete, all_ok = attempted < len(results) or "error" in statuses, all(status == "ok" for status in statuses)
    return OperationResult(
        request_id=new_id(), status="error" if incomplete else "ok",
        data={"results": results, "attempted": attempted, "total": len(results), "all_ok": all_ok,
              "stopped_after": stopped_after, "stop_reason": stop},
        error=DomainError("batch_incomplete", "Inspect individual results: earlier successes remain; skipped operations "
                          "did not run").to_dict() if incomplete else None,
        warnings=() if all_ok else ("Not every operation finished successfully; approval/async acceptance is not "
                                    "application.",)).to_dict()
