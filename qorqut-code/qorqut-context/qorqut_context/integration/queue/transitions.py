from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.discussion.events import emit_event

from ...input_modes import ACTION_DIGEST_PREFIX
from .outcomes import TerminalOutcomes, require_outcomes
from .queue import (TERMINAL_STATES, detail, encode, event_ids, insert, pending_control, require, require_system,
                    stored_input, update)

SOURCE_TYPE = "context_inputs"
MESSAGE_LIMIT = 2000
BLOCKED_ERROR_LIMIT = 180
BLOCKED_NEXT_STEP = ("Yours to resolve: context_queue_get, one context_queue_retry, then a blocking Signoff for the owner "
                     "if it stays blocked.")
_INVALID, _CONFLICT = "invalid_transition", "state_conflict"
_UNFINISHED = f"state NOT IN {TERMINAL_STATES} ORDER BY sequence"


def _system(uow, driver_id, *, write=True):
    require_system(uow, driver_id, "advance the Context queue", write=write)


def _input(uow, driver_id, input_id, *states, **needed):
    _system(uow, driver_id)
    for outcomes in needed.values():
        require_outcomes(outcomes)
    row = stored_input(uow, input_id)
    require(row["state"] in states, f"A {row['state']} Context input cannot take this transition", _INVALID,
            details={"current_state": row["state"]})
    return row


def _move(uow, row, state, **columns):
    require(update(uow, "context_inputs", {"state": state, **columns},
                   **{name: row[name] for name in ("id", "state", "attempt")}),
            "The Context input changed before this transition was saved", _CONFLICT)


def _view(uow, input_id):
    return detail(uow, stored_input(uow, input_id))


def _concise(error):
    require(isinstance(error, Mapping) and isinstance(error.get("code"), str) and isinstance(error.get("message"), str),
            "A queue error requires a code and message")
    phase = error.get("phase")
    return {"code": error["code"], "message": error["message"][:MESSAGE_LIMIT], "retryable": error.get("retryable") is True,
            **({"details": {"phase": phase}} if isinstance(phase, str) else {})}


def _saved(error, summary, automatic=None):
    require(automatic is None or summary["retryable"] and isinstance(automatic.get("due_at"), str),
            "Only a retryable failure can plan an automatic retry, and it needs its due time")
    return {**{name: value for name, value in error.items() if isinstance(name, str) and name != "automatic_retry"},
            **summary, **({} if automatic is None else {"automatic_retry": dict(automatic)})}


def head(uow, *, driver_id):
    _system(uow, driver_id, write=False)
    row = uow.connection.execute(f"SELECT * FROM context_inputs WHERE {_UNFINISHED} LIMIT 1").fetchone()
    return row and detail(uow, row)


def get(uow, *, driver_id: str, input_id: str) -> dict:
    _system(uow, driver_id, write=False)
    return _view(uow, input_id)


def source_key(row) -> tuple[str, str]:
    """The source an input changes; ``row`` is a stored one or one of ``order``. All Action digests are one source."""
    if row["input_kind"] == "action":
        return "action", row["item_id"]
    path = row["path"] if "path" in row.keys() else json.loads(row["payload_json"])["path"]
    digest = isinstance(path, str) and path.startswith(ACTION_DIGEST_PREFIX)
    return "general", ACTION_DIGEST_PREFIX if digest else path


def automatic_retry(row):
    """The automatic retry a blocked input is waiting for (``{retry, of, due_at}``, or ``{retry, aside, due_at}`` for one
    that has stepped aside), or None when none is planned."""
    if row["state"] != "blocked" or row["error_json"] is None:
        return None
    planned = json.loads(row["error_json"]).get("automatic_retry")
    return planned if isinstance(planned, Mapping) and isinstance(planned.get("due_at"), str) else None


def order(uow, *, driver_id: str) -> dict:
    """The oldest input for each of the driver's next steps, and every blocked input.

    A blocked input holds later inputs of its own source. One that waits for one of its first automatic retries is ``next``
    and so holds all later inputs; those waiting for a later one are ``aside``, in queue order.
    """
    _system(uow, driver_id, write=False)
    retries = {row[0] for row in uow.connection.execute(
        "SELECT input_id FROM context_input_controls WHERE status='pending' AND intent='retry'")}
    result, sources = {"processing": None, "discard": None, "retry": None, "next": None, "aside": [], "blocked": []}, set()
    for row in map(dict, uow.connection.execute(
            "SELECT sequence, id, project_id, input_kind, item_id, state, attempt, error_json, "
            f"json_extract(payload_json, '$.path') AS path FROM context_inputs WHERE {_UNFINISHED}")):
        state, key = row["state"], source_key(row)
        step = {"discard_requested": "discard", "queued": "next"}.get(state, state)
        if state == "blocked":
            result["blocked"].append(row)
            planned = automatic_retry(row)
            step = ("retry" if row["id"] in retries else None if not planned
                    else "aside" if planned.get("aside") else "next")
        if step == "aside":
            if key not in sources:
                result["aside"].append(row)
        elif step and result[step] is None and (step in ("processing", "discard") or key not in sources):
            result[step] = row
        sources.add(key)
    return result


def used_event_ids(uow, *, driver_id):
    _system(uow, driver_id, write=False)
    return event_ids(uow)


def _startable(uow, driver_id, input_id, **needed):
    row = _input(uow, driver_id, input_id, "queued", "blocked", **needed)
    now = order(uow, driver_id=driver_id)
    require(now["processing"] is None, "Another Context input is processing", _INVALID)
    retried, control = row["state"] == "blocked", None
    if retried:
        control = pending_control(uow, input_id)
        require(control and control["intent"] == "retry", "A blocked input restarts only after a retry request", _INVALID)
    first = now["retry" if retried else "next"]
    require(first and first["id"] == input_id, "An earlier input for the same source or an earlier retry goes first"
            if retried else "Only the next input in queue order may start", _INVALID)
    return row, control


def _resolve(uow, control, status, result):
    if control is None:
        return result
    evidence = json.loads(control["result_json"] or "{}").get("request_evidence")
    if evidence is not None:
        result = {**result, "request_evidence": evidence, "control_id": control["id"]}
    update(uow, "context_input_controls", {"status": status, "resolved_at": utc_now(), "result_json": encode(result)},
           id=control["id"])
    return result


def _attempt(uow, row, control, state, resolution, *, event_id, error=None, **finish):
    attempt = row["attempt"] + 1
    _move(uow, row, state, attempt=attempt, context_event_id=event_id, error_json=error)
    insert(uow, "context_input_attempts", input_id=row["id"], attempt=attempt, context_event_id=event_id,
           cause="retry" if control else "queue", control_id=control and control["id"], error_json=error,
           **{"started_at": utc_now(), **finish})
    _resolve(uow, control, "applied", {"outcome": resolution, "attempt": attempt})
    return attempt


def _refused(uow, row, control, saved):
    now = utc_now()
    return _attempt(uow, row, control, "blocked", "preflight_failed", event_id=row["context_event_id"],
                    error=encode(saved), started_at=now, outcome="blocked", finished_at=now)


def _request(uow, row, intent, driver_id, at, evidence):
    insert(uow, "context_input_controls", id=new_id(), project_id=row["project_id"], input_id=row["id"], intent=intent,
           expected_state="blocked", requested_by=driver_id, requested_at=at, status="pending",
           result_json=encode({"request_evidence": evidence}))


def request_automatic_retry(uow, *, driver_id, input_id, at):
    row = _input(uow, driver_id, input_id, "blocked")
    planned = automatic_retry(row)
    require(planned and planned["due_at"] <= at, "No automatic retry of this input is due", _INVALID)
    require(not pending_control(uow, input_id), "A control request for this input is already pending", "control_pending")
    _request(uow, row, "retry", driver_id, at, {
        "automatic": True, "retry": planned["retry"], "of": planned.get("of"), "after_attempt": row["attempt"],
        "due_at": planned["due_at"]})
    return _view(uow, input_id)


def start_attempt(uow, *, driver_id: str, input_id: str, context_event_id: str) -> dict:
    row, control = _startable(uow, driver_id, input_id)
    require(not uow.connection.execute(
        "SELECT 1 FROM context_inputs WHERE context_event_id=:event AND id!=:input UNION "
        "SELECT 1 FROM context_input_attempts WHERE context_event_id=:event AND input_id!=:input",
        {"event": context_event_id, "input": input_id}).fetchone(),
        "A Context event ID is already used by another input or attempt", "id_collision")
    _attempt(uow, row, control, "processing", "attempt_started", event_id=context_event_id)
    return _view(uow, input_id)


def record_preflight_failure(uow, *, driver_id, input_id, error, ordubashy_id, automatic_retry=None,
                             notify=False):
    """Block an input that could not start. ``notify`` sends the coordinator the attempt's notice; a failure with no
    planned ``automatic_retry`` always does."""
    row, control = _startable(uow, driver_id, input_id)
    summary = _concise(error)
    attempt = _refused(uow, row, control, _saved(error, summary, automatic_retry))
    if notify or automatic_retry is None:
        _notify_blocked(uow, driver_id, input_id, row["context_event_id"], attempt, summary, ordubashy_id)
    return _view(uow, input_id)


def _notify(uow, driver_id, ordubashy_id, input_id, attempt, event_type, summary, *others) -> int:
    event = uow.connection.execute(
        "SELECT 1 FROM principals p JOIN agent_profiles a ON a.agent_id=p.id WHERE p.id=? AND p.kind='agent' AND p.active=1 "
        "AND a.status='active'", (ordubashy_id,)).fetchone() and emit_event(
            uow, project_id=None, source_type=SOURCE_TYPE, source_id=input_id, source_revision=attempt,
            actor_id=driver_id, event_type=event_type, summary=summary,
            required=tuple(dict.fromkeys(filter(None, (ordubashy_id, *others)))))
    require(event is not None, "The Context handoff recipient must be an active agent that can receive Global notices")
    return event


def _error_text(error):
    return f"Error: {error['code']}: {error['message'][:BLOCKED_ERROR_LIMIT]}"


def _notify_blocked(uow, driver_id, input_id, context_event_id, attempt, error, ordubashy_id) -> int:
    """The single intervention notice of one attempt, sent when nothing is planned or when a day of automatic retries did not
    clear a passing failure. The instruction comes before the error text, which is the part a length limit may cut."""
    event = f" (event {context_event_id})" if context_event_id else ""
    return _notify(uow, driver_id, ordubashy_id, input_id, attempt, "context.input_blocked",
                   f"Context input {input_id} is blocked on attempt {attempt}{event}; later inputs for the same source "
                   f"wait. {BLOCKED_NEXT_STEP} {_error_text(error)}")


def _finish_attempt(uow, row, outcome, **columns):
    require(update(uow, "context_input_attempts", {"outcome": outcome, "finished_at": utc_now(), **columns},
                   input_id=row["id"], attempt=row["attempt"], outcome=None),
            "The processing attempt is not open", _CONFLICT)


def _close(uow, row, state, saved, outcomes):
    _move(uow, row, state, result_json=encode(saved), error_json=None)
    final = stored_input(uow, row["id"])
    outcomes.record(uow, final)
    return detail(uow, final)


def record_published(uow, *, driver_id: str, input_id: str, result: Mapping[str, Any], handoff_note: Mapping[str, Any],
                     ordubashy_id: str, outcomes: TerminalOutcomes) -> dict:
    """``result`` names the verified event and its ``published_commit``; ``handoff_note`` is that event's own note.

    A requested discard that found the event published is rejected. The note of an Action input notifies nobody. An input
    the coordinator was told is blocked sends one notice that it published, unless the handoff notice already says so.
    """
    row = _input(uow, driver_id, input_id, "processing", "discard_requested", outcomes=outcomes)
    note = handoff_note
    require(isinstance(note, Mapping) and set(note) == {"disposition", "text"} and isinstance(note["text"], str)
            and note["disposition"] in ("prepared", "empty") and (note["disposition"] == "prepared") == bool(note["text"]),
            "A publication requires the committed handoff_note with disposition prepared and nonempty text, "
            "or disposition empty and empty text")
    event_id = row["context_event_id"]
    require(isinstance(result, Mapping) and result.get("context_event_id") == event_id
            and isinstance(result.get("published_commit"), str) and result["published_commit"],
            "A publication result requires its exact event and published commit")
    notice = None
    if note["text"] and row["input_kind"] != "action":
        notice = _notify(uow, driver_id, ordubashy_id, input_id, row["attempt"], "context.handoff_published",
                         f"Context input {input_id} published as event {event_id}: a handoff note is prepared")
    elif uow.connection.execute("SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? AND event_type="
                                "'context.input_blocked'", (SOURCE_TYPE, input_id)).fetchone():
        _notify(uow, driver_id, ordubashy_id, input_id, row["attempt"], "context.input_unblocked",
                f"Context input {input_id}, reported blocked, has now published. Nothing is left to resolve: withdraw its "
                "Signoff if one is still open.")
    saved = {**result, "handoff_note": {name: note[name] for name in ("disposition", "text")}, "handoff_event_id": notice}
    if row["state"] == "processing":
        _finish_attempt(uow, row, "published", result_json=encode(saved))
    else:
        _resolve(uow, pending_control(uow, input_id), "rejected",
                 {"outcome": "already_published", "context_event_id": event_id})
    return _close(uow, row, "published", saved, outcomes)


def record_blocked(uow, *, driver_id, input_id, error, ordubashy_id, automatic_retry=None, notify=False):
    row = _input(uow, driver_id, input_id, "processing")
    summary = _concise(error)
    saved = encode(_saved(error, summary, automatic_retry))
    if notify or automatic_retry is None:
        _notify_blocked(uow, driver_id, input_id, row["context_event_id"], row["attempt"], summary, ordubashy_id)
    _finish_attempt(uow, row, "blocked", error_json=saved)
    _move(uow, row, "blocked", error_json=saved)
    return _view(uow, input_id)


def record_discarded(uow, *, driver_id, input_id, result, outcomes):
    row = _input(uow, driver_id, input_id, "discard_requested", outcomes=outcomes)
    saved = _resolve(uow, pending_control(uow, input_id), "applied", {**result, "outcome": "discarded"})
    return _close(uow, row, "discarded", saved, outcomes)


def record_refusal_discarded(uow, *, driver_id, input_id, error, ordubashy_id, caller_id, outcomes):
    row, control = _startable(uow, driver_id, input_id, outcomes=outcomes)
    summary = {**_concise(error), "retryable": False}
    attempt = _refused(uow, row, control, {name: value for name, value in {**error, **summary}.items()
                                           if isinstance(name, str)})
    _request(uow, row, "discard", driver_id, utc_now(), {"reason": "refused_unretryable", "error": summary})
    _move(uow, stored_input(uow, input_id), "discard_requested")
    notice = _notify(
        uow, driver_id, ordubashy_id, input_id, attempt, "context.input_discarded",
        f"Context input {input_id} was refused and discarded on attempt {attempt}; nothing was published and Context "
        "continues. A retry cannot fix this: read the Context again and submit a new change if it is still wanted. "
        + _error_text(summary), caller_id)
    event_id = row["context_event_id"]
    return record_discarded(uow, driver_id=driver_id, input_id=input_id, outcomes=outcomes, result={
        "context_event_id": event_id, "context": "no_event" if event_id is None else "no_draft", "mechanical": True,
        "refusal": summary, "notice_event_id": notice})


def record_discard_failure(uow, *, driver_id, input_id, error):
    row = _input(uow, driver_id, input_id, "discard_requested")
    _move(uow, row, "discard_requested", error_json=encode(_concise(error)))
    return _view(uow, input_id)
