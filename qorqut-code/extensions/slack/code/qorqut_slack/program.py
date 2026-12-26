from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain

from .client import validate_payload
from .operations import OPERATION, PROGRAM

# chat.postMessage has no request id: after the dispatch_intent checkpoint, attempts only look for the message.
QUEUE = "slack"
ATTEMPTS = 8
CLOCK_TOLERANCE = 30  # seconds this computer's clock may run ahead of Slack's
_REQUIRED = {"scope", "team_id", "user_id", "conversation_id", "text"}
_FIELDS = _REQUIRED | {"thread_ts"}


def _string(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


DEFINITION = schema({
    "scope": {"const": "global"}, "team_id": _string(40), "user_id": _string(40),
    "conversation_id": {"type": "string", "pattern": r"^[CDG][A-Z0-9]{2,20}$"}, "text": _string(4000),
    "thread_ts": {"type": "string", "pattern": r"^[0-9]{1,12}\.[0-9]{1,8}$"}}, tuple(sorted(_REQUIRED)))
_UNSENT = {"operation_unavailable", "slack_rate_limited"}  # after an intent these prove nothing
_UNKNOWN = "The Slack send outcome is not yet known"


def fingerprint(args) -> str:
    """Checkpointed, so a changed job cannot adopt another's checkpoint."""
    wanted = {key: args.get(key) for key in _FIELDS}
    return hashlib.sha256(json.dumps(wanted, sort_keys=True).encode()).hexdigest()


def _retry_after(exc):
    details = plain(exc.details) if exc.details is not None else {}
    seconds = details.get("retry_after")
    return max(15, min(seconds, 600)) if isinstance(seconds, int) else 15


def _pending(control, message, *, sent=True, retry_after=15):
    if control.job.get("attempts", 0) < ATTEMPTS:
        return ProgramPending(retry_after=retry_after)
    if sent:
        raise DomainError("external_unconfirmed", message + " after bounded recovery; it was not repeated",
                          retryable=False)
    raise DomainError("operation_unavailable", message + "; nothing was sent", retryable=False)


def _done(receipt):
    return ProgramResult(data={"operation": OPERATION, "receipt": receipt})


def _accept(control, conversation_id, ts, digest):
    receipt = {"conversation_id": conversation_id, "ts": ts, "fingerprint": digest, "state": "accepted"}
    control.checkpoint("external_receipt", receipt)
    return _done(receipt)


class SlackSendProgram:
    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        if self.operations is None:
            return _pending(control, "Slack sending is not installed", sent=False)
        if (not isinstance(args, dict) or not _REQUIRED <= set(args) <= _FIELDS or args["scope"] != "global"
                or control.job["project_id"] is not None):
            raise DomainError("invalid_plan", "Slack send job is malformed")
        validate_payload(args["conversation_id"], args["text"])
        digest = fingerprint(args)
        stored = control.saved("external_receipt")
        if stored is not None:
            if (not isinstance(stored, dict) or stored.get("fingerprint") != digest or stored.get("state") != "accepted"
                    or stored.get("conversation_id") != args["conversation_id"]
                    or not isinstance(stored.get("ts"), str)):
                raise DomainError("external_result_invalid", "The saved Slack receipt does not match this job")
            return _done(plain(stored))
        intent = control.saved("dispatch_intent")
        if intent is not None:
            return self._look(control, args, digest, intent)
        with control.service.database.read() as uow:
            record = self._authorize(control, args, uow)
        client = self.operations.client(record)
        control.check()
        try:
            who = client.auth_test()
        except DomainError as exc:
            if exc.code not in _UNSENT:
                raise
            return _pending(control, "Slack is unavailable", sent=False, retry_after=_retry_after(exc))
        if (who["team_id"], who["user_id"]) != (args["team_id"], args["user_id"]):
            raise DomainError("forbidden", "The connected Slack account differs from the approved one; nothing was sent")
        now = datetime.now(timezone.utc)
        with control.service.database.transaction() as uow:
            control.checkpoint("dispatch_intent", {
                "at": now.isoformat(timespec="seconds"), "oldest": f"{now.timestamp() - CLOCK_TOLERANCE:.6f}",
                "fingerprint": digest}, uow=uow)
        try:
            posted = client.post(args["conversation_id"], args["text"], args.get("thread_ts"))
        except DomainError as exc:
            if exc.code not in _UNSENT:
                raise  # refused by Slack: nothing was posted
            return _pending(control, _UNKNOWN)
        if not isinstance(posted.get("ts"), str):
            return _pending(control, _UNKNOWN)
        return _accept(control, posted["conversation_id"], posted["ts"], digest)

    # The durable intent decides what an attempt may do, never its number.
    recover = run

    def _look(self, control, args, digest, intent):
        if (not isinstance(intent, dict) or intent.get("fingerprint") != digest
                or not isinstance(intent.get("oldest"), str)):
            raise DomainError("external_result_invalid", "The saved Slack intent does not match this job")
        record = self.operations.settings()
        if record is None:
            return _pending(control, "Slack sending is not installed")
        control.check()
        try:
            found = self.operations.client(record).history(
                args["conversation_id"], limit=100, oldest=intent["oldest"], thread_ts=args.get("thread_ts"))
        except DomainError as exc:
            if exc.code not in _UNSENT:
                raise
            return _pending(control, "The Slack lookup is unavailable", retry_after=_retry_after(exc))
        oldest = float(intent["oldest"])
        for message in found["messages"]:
            # Slack returns &, < and > escaped.
            text = message["text"]
            unescaped = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
            if (message["user_id"] == args["user_id"] and message["ts"] and float(message["ts"]) >= oldest
                    and args["text"] in (text, unescaped)):
                return _accept(control, args["conversation_id"], message["ts"], digest)
        return _pending(control, "The Slack message was not found after the send")

    def _authorize(self, control, args, uow):
        from qorqut.background.approved_send import approved_send_plan
        job, app = control.job, control.service.app
        denied = DomainError("forbidden", "This Slack send job is not backed by an approved owner Signoff")
        agent_id = job.get("initiated_by_principal_id")
        if (job.get("definition_ref_json") or {}).get(OPERATION) != {"operation": OPERATION, "agent_id": agent_id}:
            raise denied
        context = app.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        app.authorize(context, app.registry.get(OPERATION), (), uow, namespace="global")
        record = self.operations._access(context, uow)
        if (record["team_id"], record["user_id"]) != (args["team_id"], args["user_id"]):
            raise DomainError("forbidden", "The Slack connection changed since approval; nothing was sent")
        given = approved_send_plan(job, args, OPERATION, uow).arguments
        if (given.get("text") != args["text"] or given.get("thread_ts") != args.get("thread_ts")
                or given.get("conversation_id", args["conversation_id"]) != args["conversation_id"]):
            raise denied
        return record


def register_program(programs, operations):
    program = SlackSendProgram(operations)
    programs.register(Program(
        PROGRAM, 1, DEFINITION, program.run, {}, (), (), scope_kinds=("global",), external=True,
        recover=program.recover, timeout_seconds=120, routine_allowed=False, background_queue=QUEUE))
    return program
