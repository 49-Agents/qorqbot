from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import time

from qorqut_operations.application.plans import schema
from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, plain

from . import PROGRAM, SEND, sender
from .operations import validate_payload

# Messages has no request id: after the dispatch_intent checkpoint, attempts only look for the message.
ATTEMPTS = 8
SETTLE = 10.0  # seconds the sending attempt waits for Messages to store and send
_FIELDS = ("scope", "chat_id", "chat_guid", "text")


def _string(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


JOB_SCHEMA = schema({"scope": {"const": "global"}, "chat_id": _string(256), "chat_guid": _string(512),
                     "text": _string(16384)}, _FIELDS)


def _done(receipt):
    return ProgramResult(data={"operation": SEND, "receipt": receipt})


class IMessageSendProgram:
    def __init__(self, operations, *, send=sender.send, settle=SETTLE):
        self.operations, self.send, self.settle = operations, send, settle

    def run(self, control, args):
        if (not isinstance(args, dict) or set(args) != set(_FIELDS) or args["scope"] != "global"
                or control.job["project_id"] is not None):
            raise DomainError("invalid_plan", "iMessage send job is malformed")
        validate_payload(args["chat_id"], args["text"])
        digest = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        receipt, intent = control.saved("external_receipt"), control.saved("dispatch_intent")
        for saved in (receipt, intent):
            if saved is not None and (not isinstance(saved, dict) or saved.get("fingerprint") != digest):
                raise DomainError("external_result_invalid", "The saved iMessage state does not match this job")
        if receipt is not None:
            return _done(plain(receipt))
        if intent is not None:
            return self._look(control, args, digest, intent["after"])
        with control.service.database.read() as uow:
            self._authorize(control, args, uow)
        # Under the privacy rules of now: a chat hidden since the proposal gets nothing.
        client = self.operations.messages()
        if client.chat(args["chat_id"]) is None:
            raise DomainError("not_found", "This conversation is no longer in the owner's Messages chat list; nothing was sent")
        after = client.newest_row()
        control.check()
        with control.service.database.transaction() as uow:
            control.checkpoint("dispatch_intent", {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                   "after": after, "fingerprint": digest}, uow=uow)
        self.send(args["chat_guid"], args["text"])  # raises only when it is proven that nothing was sent
        return self._look(control, args, digest, after, wait=self.settle)

    # The saved intent decides what an attempt may do, never its number.
    recover = run

    def _look(self, control, args, digest, after, wait=0.0):
        deadline = time.monotonic() + wait
        while True:
            control.check()
            try:
                found = self.operations.messages().own_message(args["chat_id"], args["text"], after)
            except DomainError:
                found = None  # unreadable now says nothing about the message
            if found is not None and found["state"] == "sent":
                receipt = {"message_id": found["id"], "sent_at": found["sent_at"], "chat_id": args["chat_id"],
                           "fingerprint": digest, "state": "accepted"}
                control.checkpoint("external_receipt", receipt)
                return _done(receipt)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        if control.job.get("attempts", 0) < ATTEMPTS:
            return ProgramPending(retry_after=15)
        if found is not None and found["state"] == "failed":
            raise DomainError("external_failed", "Messages could not deliver this message; it was not repeated. It is marked "
                              "Not Delivered in the Messages app")
        raise DomainError("external_unconfirmed", "The message was handed to Messages and could not be confirmed as sent; it was "
                          "not repeated. Look in the Messages app before proposing it again")

    def _authorize(self, control, args, uow):
        from qorqut.background.approved_send import approved_send_plan
        job, app = control.job, control.service.app
        denied = DomainError("forbidden", "This iMessage send job is not backed by an approved owner Signoff")
        agent_id = job.get("initiated_by_principal_id")
        if (job.get("definition_ref_json") or {}).get(SEND) != {"operation": SEND, "agent_id": agent_id}:
            raise denied
        context = app.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        app.authorize(context, app.registry.get(SEND), (), uow, namespace="global")
        self.operations.access(context, uow)
        given = approved_send_plan(job, args, SEND, uow).arguments
        if any(given.get(key) != args[key] for key in ("chat_id", "text")):
            raise denied


def register_program(programs, operations):
    program = IMessageSendProgram(operations)
    programs.register(Program(
        PROGRAM, 1, JOB_SCHEMA, program.run, {}, (), (), scope_kinds=("global",), external=True,
        recover=program.recover, timeout_seconds=120, routine_allowed=False, background_queue="imessage"))
    return program
