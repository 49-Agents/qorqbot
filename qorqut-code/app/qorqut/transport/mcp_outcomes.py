"""Small, ordered MCP outcome indexes. Never change dispatch, receipts or the meaning of isError."""

import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.records.public_ids import is_public

from qorqut.native_chat.references import presentation
from .mcp_presentation import RESULT_CHARACTER_BUDGET, select, serialize

# Error text has been observed clipped around 10k, even when similar successes fit.
BATCH_ERROR_BUDGET = 9_500
LARGEST_ACCEPTED = 46_419       # characters; above that a harness may keep the text from the transcript Chat reads
LOST_LINES_NAMED = 8
_BROWSER_CAUTION = "The command may have affected the page. Inspect the page before repeating the command."
_SCALAR_LIMIT = 64
_ID_BOUND = 64
_SEND_UNFINISHED = frozenset({"queued", "dispatching", "uncertain", "failed", "cancelled"})
_JOB_DONE_STATES = frozenset({"succeeded", "completed", "done"})
_JOB_ONLY_KEYS = frozenset({"job_id", "job", "state", "status", "kind", "definition_digest", "queued", "accepted"})
_RESOLUTION_LISTS = ("saved", "remaining", "missing", "conflicts", "pending")
_RECEIPT_DATA_IDS = ("id", "revision", "task_id", "signoff_id", "submission_id", "message_id", "job_id", "event_id")
_RECEIPT_NESTED_KEYS = ("task", "signoff", "submission", "message", "outcome", "action")
_RECEIPT_NESTED_FIELDS = ("id", "revision", "state", "status", "event_id", "action_id")


def _bounded_scalar(value, limit=_SCALAR_LIMIT):
    if not isinstance(value, str) or not value:
        return None
    return value if len(value) <= limit else value[:limit]


def _bounded_id(value, limit=256):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value and len(value) <= limit:
        return value
    return None


def _resolution_facts(data):
    """Extract allowlisted, bounded inbox resolution clauses and counts without owner text or diagnostics."""
    event_state = _bounded_scalar(data.get("event_state"))
    counts = dict(data["counts"]) if isinstance(data.get("counts"), dict) else {}
    breakdown_omitted = bool(data.get("breakdown_omitted"))
    extracted = {}
    if event_state is not None:
        extracted["event_state"] = event_state
    if not breakdown_omitted:
        saved = []
        for item in data.get("saved") or () if isinstance(data.get("saved"), list) else ():
            if not isinstance(item, dict):
                continue
            row = {k: _bounded_scalar(item[k]) for k in ("clause", "kind") if _bounded_scalar(item.get(k)) is not None}
            ident = _bounded_id(item.get("id"))
            if ident is not None:
                row["id"] = ident
            if row:
                saved.append(row)
        remaining = [val for item in (data.get("remaining") or () if isinstance(data.get("remaining"), list) else ())
                     if (val := _bounded_scalar(item)) is not None]
        missing = []
        for item in data.get("missing") or () if isinstance(data.get("missing"), list) else ():
            if not isinstance(item, dict):
                continue
            row = {k: _bounded_scalar(item[k]) for k in ("clause", "kind") if _bounded_scalar(item.get(k)) is not None}
            if isinstance(item.get("fields"), list):
                row["fields"] = [val for f in item["fields"] if (val := _bounded_scalar(f)) is not None]
            if row:
                missing.append(row)
        conflicts = []
        for item in data.get("conflicts") or () if isinstance(data.get("conflicts"), list) else ():
            if not isinstance(item, dict):
                continue
            row = {k: _bounded_scalar(item[k]) for k in ("clause", "kind") if _bounded_scalar(item.get(k)) is not None}
            if row:
                conflicts.append(row)
        pending = []
        for item in data.get("pending") or () if isinstance(data.get("pending"), list) else ():
            if not isinstance(item, dict):
                continue
            row = {k: _bounded_scalar(item[k]) for k in ("clause", "kind") if _bounded_scalar(item.get(k)) is not None}
            if row:
                pending.append(row)
        lists = {"saved": saved, "remaining": remaining, "missing": missing, "conflicts": conflicts, "pending": pending}
        counts = {key: len(items) for key, items in lists.items()}
        for key, items in lists.items():
            if items:
                extracted[key] = items
    else:
        extracted["breakdown_omitted"] = True
        if isinstance(data.get("read_with"), str):
            extracted["read_with"] = _bounded_scalar(data["read_with"])
    if counts:
        extracted["counts"] = {key: int(counts.get(key, 0)) for key in _RESOLUTION_LISTS}
    return extracted, counts


def _outcome_facts(result, *, operation=None):
    """Derive bounded outcome facts and effect status once from an authorized, public-ID result."""
    if not isinstance(result, dict):
        return {"effect_status": None, "error_code": None, "inbox_counts": None, "receipt_id": None, "data": {}}
    receipt_id = result["receipt_id"] if is_public(result.get("receipt_id")) else None
    data = result.get("data")
    if not isinstance(data, dict):
        return {"effect_status": "succeeded" if result.get("status") == "ok" else None,
                "error_code": None, "inbox_counts": None, "receipt_id": receipt_id, "data": {}}
    receipt = {}
    for key in _RECEIPT_DATA_IDS:
        if key == "revision":
            if isinstance(data.get(key), int) and not isinstance(data.get(key), bool):
                receipt[key] = data[key]
        elif (val := _bounded_id(data.get(key))) is not None:
            receipt[key] = val
    for key in ("state", "status", "event_state", "error_code"):
        if (val := _bounded_scalar(data.get(key))) is not None:
            receipt[key] = val
    if isinstance(data.get("partial"), bool):
        receipt["partial"] = data["partial"]
    if presentation(data.get("user_input")):
        receipt["user_input"] = data["user_input"]      # Chat shows the owner this line from the result
    for key in _RECEIPT_NESTED_KEYS:
        nested = data.get(key)
        if not isinstance(nested, dict):
            continue
        kept = {}
        for field in _RECEIPT_NESTED_FIELDS:
            if field == "revision":
                if isinstance(nested.get(field), int) and not isinstance(nested.get(field), bool):
                    kept[field] = nested[field]
            elif field in ("state", "status"):
                if (val := _bounded_scalar(nested.get(field))) is not None:
                    kept[field] = val
            elif (val := _bounded_id(nested.get(field))) is not None:
                kept[field] = val
        if key == "signoff" and is_public(nested.get("receipt_id")):
            kept["receipt_id"] = nested["receipt_id"]
        if kept:
            receipt[key] = kept

    inbox_counts = None
    if isinstance(data.get("inbox_counts"), dict):
        inbox_counts = {key: int(data["inbox_counts"].get(key, 0))
                        for key in ("acknowledged", "still_pending", "unavailable")}
        receipt["inbox_counts"] = inbox_counts
    elif operation == "inbox_acknowledge" and any(isinstance(data.get(key), list)
                                                  for key in ("acknowledged", "still_pending", "unavailable")):
        inbox_counts = {key: len(data[key]) if isinstance(data.get(key), list) else 0
                        for key in ("acknowledged", "still_pending", "unavailable")}
        receipt["inbox_counts"] = inbox_counts

    event_state = receipt.get("event_state")
    is_resolution = (event_state is not None
                     or (operation == "inbox_resolve" and any(key in data for key in _RESOLUTION_LISTS))
                     or set(_RESOLUTION_LISTS[:4]) <= data.keys())
    res_counts = {}
    if is_resolution:
        res_data, res_counts = _resolution_facts(data)
        receipt.update(res_data)

    effect_status = None
    if result.get("status") == "ok":
        effect_status = "succeeded"
        if inbox_counts is not None:
            if inbox_counts["still_pending"] or inbox_counts["unavailable"]:
                effect_status = "incomplete"
        elif is_resolution:
            outstanding = any(res_counts.get(k, 0) for k in ("remaining", "missing", "conflicts", "pending"))
            if receipt.get("partial") is True or (event_state is not None and event_state != "handled") or outstanding:
                effect_status = "incomplete"
        elif receipt.get("partial") is True:
            effect_status = "incomplete"
        elif "message_id" in data or isinstance(data.get("message"), dict):
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            send_state = (receipt.get("state") or receipt.get("status")
                          or _bounded_scalar(msg.get("state")) or _bounded_scalar(msg.get("status")))
            if send_state in _SEND_UNFINISHED:
                effect_status = send_state
        else:
            job_obj = data.get("job") if isinstance(data.get("job"), dict) else (
                result.get("job") if isinstance(result.get("job"), dict) else {})
            has_job = bool(data.get("job_id")) or bool(job_obj.get("id"))
            signoff_receipt = (receipt.get("signoff") or {}).get("receipt_id")
            if has_job and receipt_id is None and signoff_receipt is None and set(data) <= _JOB_ONLY_KEYS:
                job_state = receipt.get("state") or receipt.get("status") or _bounded_scalar(job_obj.get("state"))
                if job_state in {"failed", "cancelled", "uncertain"}:
                    effect_status = job_state
                elif job_state not in _JOB_DONE_STATES:
                    effect_status = "accepted"
    return {"effect_status": effect_status, "error_code": receipt.get("error_code"),
            "inbox_counts": inbox_counts, "receipt_id": receipt_id, "data": receipt}


def _drop_resolution_breakdowns(data):
    """Replace oversized resolution lists with their exact counts, omission flag and reread path."""
    if not isinstance(data, dict):
        return False
    removed = False
    for key in _RESOLUTION_LISTS:
        if key in data:
            data.pop(key, None)
            removed = True
    if removed:
        data["breakdown_omitted"] = True
        if "event_state" in data:
            data["read_with"] = "inbox_list(event_id)"
    return removed


def _bounded_error(error):
    kept = select(error, ("code", "retryable", "current_revision"))
    if isinstance(error.get("details"), dict) and error["details"].get("effect_uncertain") is True:
        kept["details"] = {"effect_uncertain": True}
    message = error.get("message")
    if isinstance(message, str):
        kept["message"] = message if len(message) <= 300 else message[:300] + "…"
    return kept


def receipt_result(value, *, operation=None):
    """Project one authorized, public-ID child result into its bounded allowlisted receipt before size-cutting."""
    if not isinstance(value, dict):
        return value
    facts = _outcome_facts(value, operation=operation)
    kept = select(value, ("status", "request_id", "browser_outcome"))
    if facts["receipt_id"] is not None:
        kept["receipt_id"] = facts["receipt_id"]
    if value.get("context_refresh_required"):
        kept.update(select(value, ("configuration_revision", "context_refresh_required")))
    if value.get("warnings"):
        kept["warnings"] = value["warnings"]
    if isinstance(value.get("error"), dict):
        kept["error"] = _bounded_error(value["error"])
    for key in ("job", "signoff"):
        if isinstance(value.get(key), dict):
            kept[key] = {k: v for k in ("id", "revision", "state", "status")
                         if (v := (_bounded_id(value[key].get(k)) if k == "id" else value[key].get(k))) is not None
                         and k in value[key]}
    data = dict(facts["data"])
    raw_data = value.get("data")
    if isinstance(raw_data, dict) and raw_data.get("timeline_omitted"):
        mark = raw_data["timeline_omitted"]
        data["timeline_omitted"] = mark if isinstance(mark, str) else True
    if data:
        kept["data"] = data
        if len(serialize(kept)) > RESULT_CHARACTER_BUDGET:
            _drop_resolution_breakdowns(kept["data"])
    return kept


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


def _status(row, *, receipts=False):
    result = row.get("result", {})
    status = result.get("status")
    error = row.get("error") or result.get("error") or {}
    browser = result.get("browser_outcome", {})
    data = result.get("data")
    facts = None
    if row["state"] == "not_executed":
        status = "not_run"
    elif status == "ok":
        if "status" in browser:
            status = browser["status"]
        elif receipts:
            facts = _outcome_facts(result, operation=row.get("operation"))
            status = facts["effect_status"] or "succeeded"
        else:
            status = "succeeded"
    elif status == "error":
        details = error.get("details") or {}
        status = "uncertain" if browser.get("status") == "uncertain" or details.get("effect_uncertain") is True else "failed"
    answer = {"id": row["id"], "status": status}
    if receipts and facts is not None and facts["inbox_counts"] is not None:
        answer["inbox_counts"] = facts["inbox_counts"]
    elif (not receipts and row.get("operation") == "inbox_acknowledge"
          and status == "succeeded" and isinstance(data, dict)):
        counts = {key: len(data[key]) if isinstance(data.get(key), list) else 0
                  for key in ("acknowledged", "still_pending", "unavailable")}
        answer["inbox_counts"] = counts
        if counts["still_pending"] or counts["unavailable"]:
            answer["status"] = "incomplete"
    code = (error.get("code") or browser.get("reason") or row.get("reason")
            or (facts["error_code"] if receipts and facts is not None and answer["status"] != "succeeded" else None))
    if code:
        # A plugin's unbounded diagnostic must not crowd another label out of the index.
        answer["error_code"] = (code if isinstance(code, str) and len(serialize(code)) <= 66 else "see_full_error")
    return answer


def batch_index(wire, *, receipts=False):
    """Only operations_batch reaches this function. Envelope refusals have no executed result rows."""
    rows = wire.get("data", {}).get("results")
    if not rows:
        return wire
    return {"operation_statuses": [_status(row, receipts=receipts) for row in rows], **wire}


def _has_timeline(row):
    data = row.get("result", {}).get("data")
    return row.get("operation") == "tasks_get" and isinstance(data, dict) and bool(data.get("timeline"))


def _timeline_not_read(row):
    data = row.get("result", {}).get("data")
    return bool(row.get("timeline_omitted")) or (isinstance(data, dict) and bool(data.get("timeline_omitted")))


def _receipt(row):
    """Keep identifiers and outcome facts for a large or receipt-only result."""
    result = row.get("result")
    if not result:
        return {**select(row, ("id", "operation", "state", "reason")), "detail_omitted": True}
    facts = _outcome_facts(result, operation=row.get("operation"))
    kept = select(result, ("status", "request_id", "browser_outcome"))
    if facts["receipt_id"] is not None:
        kept["receipt_id"] = facts["receipt_id"]
    if result.get("warnings"):
        kept["warnings"] = result["warnings"]
    if isinstance(result.get("error"), dict):
        kept["error"] = _bounded_error(result["error"])
    for key in ("job", "signoff"):
        if isinstance(result.get(key), dict):
            kept[key] = select(result[key], ("id", "revision", "state", "status"))
    if facts["data"]:
        kept["data"] = facts["data"]
    return {**row, "result": kept, "detail_omitted": True,
            **({"timeline_omitted": row.get("timeline_omitted") or True}
               if _has_timeline(row) or _timeline_not_read(row) else {})}


def batch_receipts(wire):
    """Opt-in, bounded batch outcomes only. Never retain the omitted outputs on the server.

    This is not a stored result or a paging handle. The caller must ask for full detail
    up front if it needs arbitrary read contents, and never repeat writes just to get
    the omitted details. Dispatch, validation, authorization and isError are unchanged.
    """
    data = wire.get("data")
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return wire  # An envelope refusal has no per-entry receipts.
    receipts = [_receipt(row) for row in rows]
    # The owner's chat lines come on top of the limit, which is for error texts: a success may be longer.
    lines = 0 if wire.get("status") == "error" else sum(len(serialize(message)) for _, message in _chat_lines(wire))
    budget = BATCH_ERROR_BUDGET + lines
    statuses = wire.get("operation_statuses")
    all_ok = bool(data.get("all_ok", True)) and (
        all(entry.get("status") == "succeeded" for entry in statuses) if isinstance(statuses, list)
        else all(_status(row, receipts=True).get("status") == "succeeded" for row in rows))
    base_note = ("Receipt-only batch: full outputs were not returned or saved. "
                 "Verify missing details with existing authorized reads; do not repeat writes to obtain details.")
    if any(_timeline_not_read(row) or _has_timeline(row) for row in rows):
        base_note += " A normal tasks_get or timeline_get on the affected item (including a Project source) shows the omitted timeline."
    preview = {**select(wire, ("operation_statuses", "status", "request_id", "error", "warnings")),
               "result_cut": {"reason": "receipt_only", "note": base_note},
               "data": {**select(data, ("attempted", "total", "stopped_after", "stop_reason")),
                        "all_ok": all_ok, "results": receipts}}

    def trim_prose_and_ids(row):
        row = dict(row)
        result = row.get("result")
        if not isinstance(result, dict):
            return row
        result = dict(result)
        if isinstance(result.get("request_id"), str) and len(result["request_id"]) > _ID_BOUND:
            result.pop("request_id", None)
        if isinstance(result.get("error"), dict):
            result["error"] = {k: v for k, v in result["error"].items() if k != "message"}
        for key in ("job", "signoff"):
            if isinstance(result.get(key), dict) and isinstance(result[key].get("id"), str) and len(result[key]["id"]) > _ID_BOUND:
                result[key] = {k: v for k, v in result[key].items() if k != "id"}
        rdata = result.get("data")
        if isinstance(rdata, dict):
            rdata = dict(rdata)
            for key in _RECEIPT_DATA_IDS:
                if isinstance(rdata.get(key), str) and len(rdata[key]) > _ID_BOUND:
                    rdata.pop(key, None)
            for key in _RECEIPT_NESTED_KEYS:
                if isinstance(rdata.get(key), dict):
                    rdata[key] = {k: v for k, v in rdata[key].items()
                                  if not (k in ("id", "event_id", "action_id") and isinstance(v, str) and len(v) > _ID_BOUND)}
            if isinstance(rdata.get("saved"), list):
                rdata["saved"] = [{k: v for k, v in item.items()
                                   if not (k == "id" and isinstance(v, str) and len(v) > _ID_BOUND)}
                                  if isinstance(item, dict) else item for item in rdata["saved"]]
            result["data"] = rdata
        row["result"] = result
        return row

    def without_operation(row):
        kept = {k: v for k, v in row.items() if k != "operation"}
        if isinstance(kept.get("result"), dict):
            kept["result"] = {k: v for k, v in kept["result"].items() if k != "request_id"}
        return kept

    def without_breakdowns(row):
        row = dict(row)
        result = row.get("result")
        if isinstance(result, dict) and isinstance(result.get("data"), dict):
            rdata = dict(result["data"])
            if _drop_resolution_breakdowns(rdata):
                row["result"] = {**result, "data": rdata}
        return row

    def minimal(row):
        kept = select(row, ("id", "state", "reason", "timeline_omitted"))
        result = row.get("result")
        if isinstance(result, dict):
            compact = select(result, ("status", "receipt_id"))
            if isinstance(result.get("browser_outcome"), dict):
                compact["browser_outcome"] = select(result["browser_outcome"], ("status", "reason"))
            if isinstance(result.get("error"), dict):
                err = select(result["error"], ("code",))
                if isinstance(result["error"].get("details"), dict) and result["error"]["details"].get("effect_uncertain") is True:
                    err["details"] = {"effect_uncertain": True}
                if err:
                    compact["error"] = err
            for key in ("job", "signoff"):
                if isinstance(result.get(key), dict):
                    sub = select(result[key], ("state", "status"))
                    if sub:
                        compact[key] = sub
            rdata = result.get("data")
            if isinstance(rdata, dict):
                cdata = select(rdata, ("state", "status", "event_state", "partial", "counts",
                                       "breakdown_omitted", "inbox_counts", *(("user_input",) if lines else ())))
                signoff = rdata.get("signoff")
                if isinstance(signoff, dict):
                    csignoff = select(signoff, ("state", "status", "receipt_id"))
                    if csignoff:
                        cdata["signoff"] = csignoff
                if cdata:
                    compact["data"] = cdata
            kept["result"] = compact
        return {**kept, "detail_omitted": True}

    def compact_counts(row):
        row = dict(row)
        result = row.get("result")
        if isinstance(result, dict) and isinstance(result.get("data"), dict):
            rdata = dict(result["data"])
            if isinstance(rdata.get("counts"), dict):
                rdata["counts"] = {k: v for k, v in rdata["counts"].items() if v}
            if isinstance(rdata.get("signoff"), dict) and "receipt_id" in rdata["signoff"]:
                rdata["signoff"] = {"receipt_id": rdata["signoff"]["receipt_id"]}
            row["result"] = {**result, "data": rdata}
        return row

    def reduce_with(project):
        if len(serialize(preview)) <= budget:
            return
        lengths = [len(serialize(row)) for row in receipts]
        for index in sorted(range(len(receipts)), key=lengths.__getitem__, reverse=True):
            receipts[index] = project(receipts[index])
            if isinstance(receipts[index].get("result", {}).get("data"), dict) and receipts[index]["result"]["data"].get("breakdown_omitted"):
                if "inbox_list(event_id)" not in preview["result_cut"]["note"]:
                    preview["result_cut"]["note"] = base_note + " For an inbox event with an omitted breakdown, read with inbox_list(event_id)."
            if len(serialize(preview)) <= budget:
                break

    for project in (trim_prose_and_ids, without_operation, without_breakdowns, minimal, compact_counts):
        reduce_with(project)
    return preview


def _chat_line(result):
    """The line Chat shows the owner from this result, or ``None``: a ``user_input`` of any other shape is a tool's own data."""
    data = result.get("data") if isinstance(result, dict) else None
    shown = presentation(data.get("user_input")) if isinstance(data, dict) else None
    return shown and shown["message"]


def whole_line(before, after, *, card):
    """``after``, the call's result cut to size, without its Chat line when the cut reached that line: the owner sees all of it
    or none, and the agent is told. ``card``: the line stood over a card this call raised."""
    line = _chat_line(before)
    if not line or _chat_line(after) == line:
        return after
    data = {key: item for key, item in after["data"].items() if key not in ("user_input", "next")}
    missed = ("chat_message was not shown: it does not fit into this answer. The card exists; show it with request_user_input "
              "and a shorter message." if card else "Nothing was shown to the owner: this message is too long. Send it in shorter ones.")
    return {**after, "data": data, "warnings": [*after.get("warnings", []), missed]}


def _chat_lines(wire):
    """``[(row, message)]`` of the calls of a batch whose result holds a line for Chat."""
    data = wire.get("data")
    rows = data.get("results") if isinstance(data, dict) else None
    found = [(row, _chat_line(row.get("result"))) for row in rows or () if isinstance(row, dict)]
    return [(row, message) for row, message in found if message]


def name_lost_lines(wire, text):
    """``text``, the answer to the batch ``wire``, with a warning in front that names the cards whose chat line it no longer
    holds whole: Chat reads the line from this text, so the owner would never see it and nobody would know."""
    lines = _chat_lines(wire)
    if not lines:
        return text
    shown = json.loads(text)
    whole = len(text) <= LARGEST_ACCEPTED       # above it the client may put the answer in a file, where Chat reads nothing
    kept = [(row["id"], message) for row, message in _chat_lines(shown)] if whole else []
    lost = [row for row, message in lines if (row["id"], message) not in kept]
    if not lost:
        return text
    cards = [f"{row['id']} (card {(row['result'].get('signoff') or row['result']['data'].get('signoff') or {}).get('id')})"
             for row in lost[:LOST_LINES_NAMED]]
    more = f" and {len(lost) - len(cards)} more" if len(lost) > len(cards) else ""
    warning = (f"chat_message {'was not' if whole else 'may not have been'} shown, this answer is too long: {', '.join(cards)}{more}. "
               "The cards exist; show each with request_user_input.")
    return serialize({"warnings": [warning, *shown.pop("warnings", [])], **shown})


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
        note += (" A timeline cut from this text does not count as read: tasks_get sends it again, and timeline_get reads "
                 "the Task and its ancestor Tasks and Projects.")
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
