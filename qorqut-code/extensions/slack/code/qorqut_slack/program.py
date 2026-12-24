"""Durable execution of one owner-approved Slack message.

The job exists only because a ``slack_send`` Signoff was approved by the owner and applied; this program refuses any job
that cannot be traced to exactly that Signoff. Slack gives ``chat.postMessage`` no request id, so the one post is guarded
by a durable ``dispatch_intent`` checkpoint written before it. After an intent, a later attempt NEVER posts again: it only
looks for the owner's own message with the exact approved text at or after the intent time, less ``CLOCK_TOLERANCE`` seconds
for a clock that runs ahead of Slack's (the conversation history, or the thread's replies). Found, the job completes; not found, it stays pending, and after ``ATTEMPTS`` attempts it ends
``external_unconfirmed`` and is not repeated."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain

from .client import validate_payload
from .operations import OPERATION, PROGRAM

QUEUE = "slack"
ATTEMPTS = 8
CLOCK_TOLERANCE = 30   # seconds this computer's clock may run ahead of Slack's before a sent message would be missed
REQUIRED = {"scope", "team_id", "user_id", "conversation_id", "text"}
FIELDS = REQUIRED | {"thread_ts"}
DEFINITION = schema({
    "scope": {"const": "global"}, "team_id": {"type": "string", "minLength": 1, "maxLength": 40},
    "user_id": {"type": "string", "minLength": 1, "maxLength": 40},
    "conversation_id": {"type": "string", "pattern": r"^[CDG][A-Z0-9]{2,20}$"},
    "text": {"type": "string", "minLength": 1, "maxLength": 4000},
    "thread_ts": {"type": "string", "pattern": r"^[0-9]{1,12}\.[0-9]{1,8}$"}}, tuple(sorted(REQUIRED)))
UNSENT = {"operation_unavailable", "slack_rate_limited"}   # after an intent these prove nothing: look, never post again


def fingerprint(args) -> str:
    """A digest of exactly what was approved; it is checkpointed, so a changed job cannot adopt another's checkpoint."""
    wanted = {key: args.get(key) for key in sorted(FIELDS)}
    return hashlib.sha256(json.dumps(wanted, sort_keys=True).encode()).hexdigest()


def _unescaped(text):
    """Slack returns a posted text with ``&``, ``<`` and ``>`` escaped."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


class SlackSendProgram:
    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        return self._dispatch(control, args)

    # The engine hands attempts after the first to ``recover``. What happens is decided by the durable dispatch intent,
    # never by the attempt count: an attempt that never reached Slack may still post, one that did may not.
    recover = run

    def _dispatch(self, control, args):
        if self.operations is None:
            return self._pending(control, "Slack sending is not installed", sent=False)
        if (not isinstance(args, dict) or not REQUIRED <= set(args) <= FIELDS or args["scope"] != "global"
                or control.job["project_id"] is not None):
            raise DomainError("invalid_plan", "Slack send job is malformed")
        validate_payload(args["conversation_id"], args["text"])
        digest = fingerprint(args)
        stored = control.saved("external_receipt")
        if stored is not None:
            # A checkpoint is durable input but still external data: rebind it to this job before completing.
            if (not isinstance(stored, dict) or stored.get("fingerprint") != digest or stored.get("state") != "accepted"
                    or stored.get("conversation_id") != args["conversation_id"] or not isinstance(stored.get("ts"), str)):
                raise DomainError("external_result_invalid", "The saved Slack receipt does not match this job")
            return ProgramResult(data={"operation": OPERATION, "receipt": plain(stored)})
        intent = control.saved("dispatch_intent")
        if intent is not None:
            return self._recover(control, args, digest, intent)
        with control.service.database.read() as uow:
            record = self._authorize(control, args, uow)
        client = self.operations.client(record)
        control.check()
        # Nothing has been attempted yet. A Slack that is down or limiting proves nothing was posted, so wait without
        # recording an intent; the post below is the only point of no return.
        try:
            who = client.auth_test()
        except DomainError as exc:
            if exc.code in UNSENT:
                return self._pending(control, "Slack is unavailable", sent=False, retry_after=self._wait(exc))
            raise
        if (who["team_id"], who["user_id"]) != (args["team_id"], args["user_id"]):
            raise DomainError("forbidden", "The connected Slack account differs from the approved one; nothing was sent")
        now = datetime.now(timezone.utc)
        with control.service.database.transaction() as uow:
            control.checkpoint("dispatch_intent", {"at": now.isoformat(timespec="seconds"),
                                                   "oldest": f"{now.timestamp() - CLOCK_TOLERANCE:.6f}",
                                                   "fingerprint": digest}, uow=uow)
        try:
            posted = client.post(args["conversation_id"], args["text"], args.get("thread_ts"))
        except DomainError as exc:
            if exc.code in UNSENT:
                return self._pending(control, "The Slack send outcome is not yet known")
            raise           # Slack refused it (or no longer accepts the keys): nothing was posted
        if not isinstance(posted.get("ts"), str):
            return self._pending(control, "The Slack send outcome is not yet known")
        return self._settle(control, {"conversation_id": posted["conversation_id"], "ts": posted["ts"],
                                      "fingerprint": digest, "state": "accepted"})

    def _recover(self, control, args, digest, intent):
        """After a dispatch intent: look only. Never posts again, whatever Slack or the clock says."""
        if not isinstance(intent, dict) or intent.get("fingerprint") != digest or not isinstance(intent.get("oldest"), str):
            raise DomainError("external_result_invalid", "The saved Slack intent does not match this job")
        record = self.operations.settings()
        if record is None:
            return self._pending(control, "Slack sending is not installed")
        control.check()
        try:
            found = self.operations.client(record).history(args["conversation_id"], limit=100, oldest=intent["oldest"],
                                                          thread_ts=args.get("thread_ts"))
        except DomainError as exc:
            if exc.code in UNSENT:
                return self._pending(control, "The Slack lookup is unavailable", retry_after=self._wait(exc))
            raise
        oldest = float(intent["oldest"])
        for message in found["messages"]:
            if (message["user_id"] == args["user_id"] and message["ts"] and float(message["ts"]) >= oldest
                    and args["text"] in (message["text"], _unescaped(message["text"]))):
                return self._settle(control, {"conversation_id": args["conversation_id"], "ts": message["ts"],
                                              "fingerprint": digest, "state": "accepted"})
        return self._pending(control, "The Slack message was not found after the send")

    @staticmethod
    def _settle(control, receipt):
        control.checkpoint("external_receipt", receipt)
        return ProgramResult(data={"operation": OPERATION, "receipt": receipt})

    @staticmethod
    def _wait(exc):
        details = plain(exc.details) if exc.details is not None else {}
        seconds = details.get("retry_after")
        return max(15, min(seconds, 600)) if isinstance(seconds, int) else 15

    @staticmethod
    def _pending(control, message, *, sent=True, retry_after=15):
        if control.job.get("attempts", 0) >= ATTEMPTS:
            if sent:
                raise DomainError("external_unconfirmed", message + " after bounded recovery; it was not repeated", retryable=False)
            raise DomainError("operation_unavailable", message + "; nothing was sent", retryable=False)
        return ProgramPending(retry_after=retry_after)

    def _authorize(self, control, args, uow):
        """Recheck, immediately before any dispatch, everything the approval relied on."""
        job = control.job
        denied = DomainError("forbidden", "This Slack send job is not backed by an approved owner Signoff")
        marker = (job.get("definition_ref_json") or {}).get(OPERATION)
        if marker != {"operation": OPERATION, "agent_id": job.get("initiated_by_principal_id")}:
            raise denied
        app = control.service.app
        context = app.policy.context_for(job["initiated_by_principal_id"], project_id=None, review_project_id=None, uow=uow)
        app.authorize(context, app.registry.get(OPERATION), (), uow, namespace="global")
        record = self.operations._access(context, uow)
        if (record["team_id"], record["user_id"]) != (args["team_id"], args["user_id"]):
            raise DomainError("forbidden", "The Slack connection changed since approval; nothing was sent")
        self._approved(job, args, uow, denied)
        return record

    @staticmethod
    def _approved(job, args, uow, denied):
        from qorqut.background.approved_send import approved_send_plan
        plan = approved_send_plan(job, args, OPERATION, uow)
        given = plan.arguments
        if (given.get("text") != args["text"] or given.get("thread_ts") != args.get("thread_ts")
                or given.get("conversation_id", args["conversation_id"]) != args["conversation_id"]):
            raise denied


def register_program(programs, operations):
    program = SlackSendProgram(operations)
    programs.register(Program(PROGRAM, 1, DEFINITION, program.run, {}, (), (), scope_kinds=("global",), external=True,
                              recover=program.recover, timeout_seconds=120, routine_allowed=False, background_queue=QUEUE))
    return program
