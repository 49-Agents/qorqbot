"""Outcome indexes and receipts of a batch; dispatch, stored receipts and ``isError`` are decided elsewhere."""

from functools import partial
import json

from qorqut.native_chat.references import presentation
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.public_ids import is_public

from .mcp_presentation import RESULT_CHARACTER_BUDGET, select, serialize, typed

BATCH_ERROR_BUDGET = 9_500  # harnesses were seen to clip error text near 10,000 characters
LARGEST_ACCEPTED = 46_419       # characters; above that a harness may keep the text from the transcript Chat reads
LOST_LINES_NAMED = 8
_BROWSER_CAUTION = "The command may have affected the page. Inspect the page before repeating the command."
_LABEL_LIMIT = 64
_RESOLUTION_LISTS = ("saved", "remaining", "missing", "conflicts", "pending")
_ACKNOWLEDGED = ("acknowledged", "still_pending", "unavailable")
_LABELS = frozenset({"state", "status", "event_state", "error_code"})
_DATA_IDS = ("id", "revision", "task_id", "signoff_id", "submission_id", "message_id", "job_id", "event_id")
_DATA_FIELDS = (*_DATA_IDS, "state", "status", "event_state", "error_code")
_NESTED_KEYS = ("task", "signoff", "submission", "message", "outcome", "action")
_NESTED_FIELDS = ("id", "revision", "state", "status", "event_id", "action_id")


def _label(value):
    return value[:_LABEL_LIMIT] if isinstance(value, str) and value else None


def _identifier(value):
    if isinstance(value, str):
        return value if 0 < len(value) <= 256 else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _facts(source, fields):
    kept = {}
    for field in fields:
        value = source.get(field)
        value = _label(value) if field in _LABELS else _identifier(value)
        if value is not None and not (field == "revision" and isinstance(value, str)):
            kept[field] = value
    return kept


def _resolution_rows(key, value):
    rows = []
    for item in value:
        if key == "remaining":
            row = _label(item)
        elif isinstance(item, dict):
            row = {name: label for name in ("clause", "kind") if (label := _label(item.get(name))) is not None}
            if key == "saved" and (identity := _identifier(item.get("id"))) is not None:
                row["id"] = identity
            if key == "missing" and isinstance(item.get("fields"), list):
                row["fields"] = [label for field in item["fields"] if (label := _label(field)) is not None]
        else:
            continue
        if row:
            rows.append(row)
    return rows


def _resolution(data):
    if data.get("breakdown_omitted"):
        facts, counts = {"breakdown_omitted": True}, typed(data, "counts", dict)
        if isinstance(data.get("read_with"), str):
            facts["read_with"] = _label(data["read_with"])
    else:
        lists = {key: _resolution_rows(key, typed(data, key, list)) for key in _RESOLUTION_LISTS}
        facts, counts = {key: rows for key, rows in lists.items() if rows}, {key: len(rows) for key, rows in lists.items()}
    if counts:
        facts["counts"] = {key: int(counts.get(key, 0)) for key in _RESOLUTION_LISTS}
    return facts


def _acknowledged(data):
    return {key: len(typed(data, key, list)) for key in _ACKNOWLEDGED}


def _delivery_state(result, data, receipt):
    """The state of an unfinished message or background job, or None."""
    state = receipt.get("state") or receipt.get("status")
    if "message_id" in data or isinstance(data.get("message"), dict):
        message = typed(data, "message", dict)
        state = state or _label(message.get("state")) or _label(message.get("status"))
        return state if state in ("queued", "dispatching", "uncertain", "failed", "cancelled") else None
    job = typed(data if isinstance(data.get("job"), dict) else result, "job", dict)
    only_job = data.keys() <= {"job_id", "job", "state", "status", "kind", "definition_digest", "queued", "accepted"}
    if (not (data.get("job_id") or job.get("id")) or not only_job or is_public(result.get("receipt_id"))
            or "receipt_id" in receipt.get("signoff", {})):
        return None
    state = state or _label(job.get("state"))
    if state in ("succeeded", "completed", "done"):
        return None
    return state if state in ("failed", "cancelled", "uncertain") else "accepted"


def _outcome(result, operation):
    """``(effect status or None, inbox counts or None, receipt data)``."""
    ok, data = result.get("status") == "ok", result.get("data")
    effect = "succeeded" if ok else None
    if not isinstance(data, dict):
        return effect, None, {}
    receipt = _facts(data, _DATA_FIELDS)
    if isinstance(data.get("partial"), bool):
        receipt["partial"] = data["partial"]
    if presentation(data.get("user_input")):
        receipt["user_input"] = data["user_input"]      # Chat shows the owner this line from the result
    for key in _NESTED_KEYS:
        if isinstance(data.get(key), dict):
            kept = _facts(data[key], _NESTED_FIELDS)
            if key == "signoff" and is_public(data[key].get("receipt_id")):
                kept["receipt_id"] = data[key]["receipt_id"]
            if kept:
                receipt[key] = kept
    inbox = None
    if isinstance(data.get("inbox_counts"), dict):
        inbox = {key: int(data["inbox_counts"].get(key, 0)) for key in _ACKNOWLEDGED}
    elif operation == "inbox_acknowledge" and any(isinstance(data.get(key), list) for key in _ACKNOWLEDGED):
        inbox = _acknowledged(data)
    if inbox is not None:
        receipt["inbox_counts"] = inbox
    event_state = receipt.get("event_state")
    resolution = (event_state is not None or set(_RESOLUTION_LISTS[:4]) <= data.keys()
                  or operation == "inbox_resolve" and not data.keys().isdisjoint(_RESOLUTION_LISTS))
    if resolution:
        receipt.update(_resolution(data))
    if ok:
        partial = receipt.get("partial") is True
        if inbox is not None:
            incomplete = inbox["still_pending"] or inbox["unavailable"]
        elif resolution:
            counts = receipt.get("counts", {})
            incomplete = partial or event_state not in (None, "handled") or any(
                counts.get(key) for key in _RESOLUTION_LISTS[1:])
        else:
            incomplete = partial
            effect = _delivery_state(result, data, receipt) or effect
        if incomplete:
            effect = "incomplete"
    return effect, inbox, receipt


def _drop_breakdown(data):
    """In place."""
    if data.keys().isdisjoint(_RESOLUTION_LISTS):
        return
    for key in _RESOLUTION_LISTS:
        data.pop(key, None)
    data["breakdown_omitted"] = True
    if "event_state" in data:
        data["read_with"] = "inbox_list(event_id)"


def _effect_uncertain(error):
    return typed(error, "details", dict).get("effect_uncertain") is True


def _receipt_envelope(result, operation, *, child):
    """``child`` also keeps the refresh signal and bounds the job and Signoff ids."""
    data = _outcome(result, operation)[2]
    kept = select(result, ("status", "request_id", "browser_outcome"))
    if is_public(result.get("receipt_id")):
        kept["receipt_id"] = result["receipt_id"]
    if child and result.get("context_refresh_required"):
        kept.update(select(result, ("configuration_revision", "context_refresh_required")))
    if result.get("warnings"):
        kept["warnings"] = result["warnings"]
    error = result.get("error")
    if isinstance(error, dict):
        kept["error"] = select(error, ("code", "retryable", "current_revision"))
        if _effect_uncertain(error):
            kept["error"]["details"] = {"effect_uncertain": True}
        message = error.get("message")
        if isinstance(message, str):
            kept["error"]["message"] = message if len(message) <= 300 else message[:300] + "…"
    for key in ("job", "signoff"):
        if isinstance(result.get(key), dict):
            part = kept[key] = select(result[key], ("id", "revision", "state", "status"))
            if child:
                kept[key] = {name: item for name, item in part.items()
                             if (_identifier(item) if name == "id" else item) is not None}
    if data:
        kept["data"] = data
    return kept


def receipt_result(value, *, operation=None):
    """Runs before the size limit, which could cut identifiers out."""
    if not isinstance(value, dict):
        return value
    kept = _receipt_envelope(value, operation, child=True)
    mark = typed(value, "data", dict).get("timeline_omitted")
    if mark:
        kept.setdefault("data", {})["timeline_omitted"] = mark if isinstance(mark, str) else True
    if "data" in kept and len(serialize(kept)) > RESULT_CHARACTER_BUDGET:
        _drop_breakdown(kept["data"])
    return kept


def uncertain_effect():
    return DomainError("internal_error", "The operation may have applied without returning a receipt. "
                       "Verify its effect before repeating it.", details={"effect_uncertain": True})


def browser_command(value):
    status, data = value.get("status"), value.get("data")
    if status == "error":
        error = value.get("error") or {}
        reason = error.get("code")
        if reason not in ("browser_timeout", "browser_reconcile") and not _effect_uncertain(error):
            return value
        caution = _BROWSER_CAUTION
        if reason == "browser_reconcile":
            caution = "Inspect the page and reconcile the existing action before repeating the command."
        return {"browser_outcome": {"status": "uncertain", "reason": reason, "caution": caution}, **value}
    if status != "ok" or not isinstance(data, dict):
        return value
    action, stop, exit_code = data.get("action") or {}, data.get("stopped") or {}, data.get("exit_code")
    state = action.get("state") if isinstance(action, dict) else None
    if data.get("outcome") == "uncertain" or stop.get("reason") == "browser_timeout" or stop.get("effect_uncertain") is True:
        state = "uncertain"
    elif state not in ("uncertain", "pending", "running", "reconciled"):
        if not (stop or exit_code or state == "failed"):
            return value
        state = "failed"
    outcome = {"status": state, **select(stop, ("reason", "index", "not_run"))}
    if state == "uncertain":
        outcome["caution"] = _BROWSER_CAUTION
    if exit_code:
        outcome.setdefault("reason", "exit_code")
        outcome["exit_code"] = exit_code
    return {"browser_outcome": outcome, **value}


def _status(row, *, receipts=False):
    result, operation = row.get("result", {}), row.get("operation")
    status, data, browser = result.get("status"), result.get("data"), result.get("browser_outcome", {})
    error = row.get("error") or result.get("error") or {}
    inbox = code = None
    if row["state"] == "not_executed":
        status = "not_run"
    elif status == "error":
        status = "uncertain" if browser.get("status") == "uncertain" or _effect_uncertain(error) else "failed"
    elif status == "ok" and "status" in browser:
        status = browser["status"]
    elif status == "ok":
        status = "succeeded"
        if receipts:
            effect, inbox, receipt = _outcome(result, operation)
            status = effect or status
            code = receipt.get("error_code") if status != "succeeded" else None
        elif operation == "inbox_acknowledge" and isinstance(data, dict):
            inbox = _acknowledged(data)
            if inbox["still_pending"] or inbox["unavailable"]:
                status = "incomplete"
    answer = {"id": row["id"], "status": status}
    if inbox is not None:
        answer["inbox_counts"] = inbox
    code = error.get("code") or browser.get("reason") or row.get("reason") or code
    if code:
        # An extension's unbounded code must not crowd other rows out of the index.
        answer["error_code"] = code if isinstance(code, str) and len(serialize(code)) <= 66 else "see_full_error"
    return answer


def batch_index(wire, *, receipts=False):
    rows = wire.get("data", {}).get("results")
    return {"operation_statuses": [_status(row, receipts=receipts) for row in rows], **wire} if rows else wire


def _result_data(row):
    return typed(row.get("result", {}), "data", dict)


def _has_timeline(row):
    return row.get("operation") == "tasks_get" and bool(_result_data(row).get("timeline"))


def _timeline_unseen(row):
    return _has_timeline(row) or bool(row.get("timeline_omitted")) or bool(_result_data(row).get("timeline_omitted"))


def _receipt(row):
    if not row.get("result"):
        return {**select(row, ("id", "operation", "state", "reason")), "detail_omitted": True}
    return {**row, "result": _receipt_envelope(row["result"], row.get("operation"), child=False), "detail_omitted": True,
            **({"timeline_omitted": row.get("timeline_omitted") or True} if _timeline_unseen(row) else {})}


def _largest_first(rows):
    """``(index, length)`` pairs."""
    lengths = [len(serialize(row)) for row in rows]
    return sorted(enumerate(lengths), key=lambda entry: entry[1], reverse=True)


# Ever smaller forms of a receipt row, for a batch whose receipts are over the limit.

_STATE_FIELDS = {
    "browser_outcome": ("status", "reason"), "error": ("code", "details"), "job": ("state", "status"),
    "signoff": ("state", "status"),
    "data": ("state", "status", "event_state", "partial", "counts", "breakdown_omitted", "inbox_counts")}


def _with_result(row, change):
    return {**row, "result": change(row["result"])} if isinstance(row.get("result"), dict) else row


def _with_data(row, change):
    """``change`` works in place on a copy."""
    def changed(result):
        data = dict(result["data"])
        change(data)
        return {**result, "data": data}

    return _with_result(row, changed) if isinstance(row.get("result", {}).get("data"), dict) else row


def _without_prose(row):
    def short(value, keys):
        return {key: item for key, item in value.items()
                if not (key in keys and isinstance(item, str) and len(item) > _LABEL_LIMIT)}

    def trimmed(result):
        result = short(result, ("request_id",))
        if isinstance(result.get("error"), dict):
            result["error"] = {key: item for key, item in result["error"].items() if key != "message"}
        for key in ("job", "signoff"):
            if isinstance(result.get(key), dict):
                result[key] = short(result[key], ("id",))
        if isinstance(result.get("data"), dict):
            data = result["data"] = short(result["data"], _DATA_IDS)
            for key in _NESTED_KEYS:
                if isinstance(data.get(key), dict):
                    data[key] = short(data[key], ("id", "event_id", "action_id"))
            if isinstance(data.get("saved"), list):
                data["saved"] = [short(item, ("id",)) if isinstance(item, dict) else item for item in data["saved"]]
        return result

    return _with_result(row, trimmed)


def _without_operation(row):
    return _with_result({key: item for key, item in row.items() if key != "operation"},
                        lambda result: {key: item for key, item in result.items() if key != "request_id"})


def _without_breakdown(row):
    return _with_data(row, _drop_breakdown)


def _states_only(row, *, line):
    """``line``: the chat line stays too."""
    kept, result = select(row, ("id", "state", "reason", "timeline_omitted")), row.get("result")
    if isinstance(result, dict):
        parts = {key: select(result[key], (*fields, "user_input") if line and key == "data" else fields)
                 for key, fields in _STATE_FIELDS.items() if isinstance(result.get(key), dict)}
        signoff = _result_data(row).get("signoff")
        if isinstance(signoff, dict) and (states := select(signoff, ("state", "status", "receipt_id"))):
            parts["data"]["signoff"] = states
        kept["result"] = {**select(result, ("status", "receipt_id")), **{key: part for key, part in parts.items() if part}}
    return {**kept, "detail_omitted": True}


def _nonzero_counts(row):
    def change(data):
        if isinstance(data.get("counts"), dict):
            data["counts"] = {key: count for key, count in data["counts"].items() if count}
        if isinstance(data.get("signoff"), dict) and "receipt_id" in data["signoff"]:
            data["signoff"] = select(data["signoff"], ("receipt_id",))

    return _with_data(row, change)


def batch_receipts(wire):
    data = wire.get("data")
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return wire
    receipts, statuses = [_receipt(row) for row in rows], wire.get("operation_statuses")
    if not isinstance(statuses, list):
        statuses = [_status(row, receipts=True) for row in rows]
    note = ("Receipt-only batch: full outputs were not returned or saved. Verify missing details with existing authorized "
            "reads; do not repeat writes to obtain details.")
    if any(map(_timeline_unseen, rows)):
        note += (" A normal tasks_get or timeline_get on the affected item (including a Project source) shows the omitted "
                 "timeline.")
    cut = {"reason": "receipt_only", "note": note}
    preview = {**select(wire, ("operation_statuses", "status", "request_id", "error", "warnings")), "result_cut": cut, "data": {
        **select(data, ("attempted", "total", "stopped_after", "stop_reason")),
        "all_ok": bool(data.get("all_ok", True)) and all(entry.get("status") == "succeeded" for entry in statuses),
        "results": receipts}}

    # The owner's chat lines come on top of the limit, which is for error texts: a success may be longer.
    lines = 0 if wire.get("status") == "error" else sum(len(serialize(message)) for _, message in _chat_lines(wire))

    def fits():
        return len(serialize(preview)) <= BATCH_ERROR_BUDGET + lines

    for smaller in (_without_prose, _without_operation, _without_breakdown, partial(_states_only, line=bool(lines)),
                    _nonzero_counts):
        if fits():
            break
        for index, _ in _largest_first(receipts):
            receipts[index] = smaller(receipts[index])
            if _result_data(receipts[index]).get("breakdown_omitted"):
                cut["note"] = note + " For an inbox event with an omitted breakdown, read with inbox_list(event_id)."
            if fits():
                break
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
              "and a shorter message." if card else
              "Nothing was shown to the owner: this message is too long. Send it in shorter ones.")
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
    warning = (f"chat_message {'was not' if whole else 'may not have been'} shown, this answer is too long: "
               f"{', '.join(cards)}{more}. The cards exist; show each with request_user_input.")
    return serialize({"warnings": [warning, *shown.pop("warnings", [])], **shown})


def _identified(row):
    kept = select(row, ("id", "state", "reason", "timeline_omitted"))
    if "result" in row:
        kept["result"] = select(row["result"], ("status", "request_id"))
        if _has_timeline(row):
            kept["timeline_omitted"] = True
    return {**kept, "detail_omitted": True}


def compact_error(wire):
    rows = list(wire["data"]["results"])
    note = "Full batch in structuredContent. Verify missing details; do not repeat writes."
    if any(row["status"] == "uncertain" for row in wire["operation_statuses"]):
        note += (" For unclear browser actions inspect the page, and for unclear writes verify the effect before any same-key "
                 "retry.")
    if any(map(_has_timeline, rows)):
        note += (" A timeline cut from this text does not count as read: tasks_get sends it again, and timeline_get reads "
                 "the Task and its ancestor Tasks and Projects.")
    preview = {**wire, "data": {**wire["data"], "results": rows}, "result_cut": {"note": note}}
    size = len(serialize(preview))

    def unnamed(row):
        return {**{key: item for key, item in row.items() if key != "operation"}, "detail_omitted": True}

    for smaller in (_receipt, unnamed, _identified):
        for index, length in _largest_first(rows):
            row = smaller(rows[index])
            saved = length - len(serialize(row))
            if saved > 0:
                rows[index] = row
                size -= saved
                if size <= BATCH_ERROR_BUDGET:
                    return serialize(preview)
    return serialize(preview)
