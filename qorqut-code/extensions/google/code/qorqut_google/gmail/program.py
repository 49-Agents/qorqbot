import re

from qorqut.outbound_files.mail import job_files
from qorqut.signoffs.mail_state import look_up
from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_hash, plain

from .client import NOT_CONNECTED, action_digest
from .operations import (ACTIONS, CAPABILITY, MUTATIONS, PROGRAM, QUEUE, SENDING, canonical, forward_source, job_operation,
                         native_payload)

MAX_ATTEMPTS = 8
RETRY_SECONDS = 15
# "not reached or not answered", never "refused"
PENDING_CODES = frozenset({"operation_unavailable", "email_unavailable", "provider_unavailable"})
# Queued jobs store the digest of the program definition: changing this schema gets them refused.
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["scope", "account_id", "operation", "arguments"],
          "properties": {"scope": {"const": "global"}, "account_id": {"type": "string", "minLength": 1, "maxLength": 200},
                         "source_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                         "operation": {"enum": sorted(job_operation(name) for name in MUTATIONS)}, "arguments": {"type": "object"}}}
_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _invalid_plan(message):
    return DomainError("invalid_plan", message)


class GmailMutationProgram:
    """Posts the action at most once: the intent is checkpointed first, after which only the receipt is read."""

    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        return self._dispatch(control, args, recover=False)

    def recover(self, control, args):
        return self._dispatch(control, args, recover=True)

    def _dispatch(self, control, args, *, recover):
        if args.get("scope") != "global" or control.project_id:
            raise _invalid_plan("Gmail mutation job has an invalid scope")
        account_id, operation, payload = args.get("account_id"), args.get("operation"), args.get("arguments")
        if not isinstance(account_id, str) or not account_id:
            raise _invalid_plan("Gmail mutation job has no frozen account identity")
        if not isinstance(operation, str) or not isinstance(payload, dict) or operation not in ACTIONS:
            raise _invalid_plan("Gmail mutation job is malformed or names an unknown operation")
        action, job_id = ACTIONS[operation], control.job["id"]
        with control.service.database.read() as uow:
            self._authorize(control, args, uow)
        client = self.operations.gmail.at(account_id)
        intent = control.saved("dispatch_intent")
        if client.connection() is None:
            if intent is not None:
                return self._pending(control, "Gmail is not connected to the approved account")
            reason = "The Gmail account this was approved for is not connected" if client.connections() else NOT_CONNECTED
            raise DomainError("operation_unavailable", reason + "; nothing was sent", retryable=False)
        recover = recover or intent is not None
        request, digest = None, (intent or {}).get("digest")
        if not recover:
            # The fixed copies the owner saw; a missing or changed one stops the send before anything.
            files = job_files(control.job, payload) if payload.get("attachments") else []
            attached = self.operations.outbox.engine_attachments(files) if files else ()
            request = {**native_payload(payload, attached), "account_id": account_id}
            digest = action_digest(job_id, action, request)
        receipt = control.saved("external_receipt")
        # Not final: ask the engine again, a late completion may show.
        if isinstance(receipt, dict) and receipt.get("state") in {"prepared", "uncertain"}:
            receipt, recover = None, True
        if receipt is not None:
            # The checkpoint is still external data.
            self._validate_receipt(receipt, job_id, action, account_id, digest)
            return self._receipt_result(control, operation, receipt)
        control.check()
        if recover:
            try:
                receipt = client.receipt(job_id)
            except DomainError as error:
                if error.code in PENDING_CODES:
                    return self._pending(control, "The Gmail receipt lookup is unavailable")
                raise
            if receipt is None:
                return self._pending(control, "The Gmail action has no durable receipt")
            self._validate_receipt(receipt, job_id, action, (intent or {}).get("account_id", account_id), digest)
        else:
            if (canonical(operation) == "google_gmail_forward"
                    and args.get("source_digest") != canonical_hash(forward_source(client, payload["forward_message_id"]))):
                raise _invalid_plan("The forwarded message differs from the approved content")
            with control.service.database.transaction() as uow:
                control.checkpoint("dispatch_intent", {"operation": operation, "action": action, "account_id": account_id,
                                                       "digest": digest}, uow=uow)
            try:
                receipt = client.mutation(job_id, action, request)
            except DomainError as error:
                if error.code in PENDING_CODES:
                    return self._pending(control, "The Gmail action dispatch is unconfirmed")
                raise
            self._validate_receipt(receipt, job_id, action, account_id, digest)
            if receipt.get("state") in {"completed", "failed"}:
                control.checkpoint("external_receipt", plain(receipt))
        return self._receipt_result(control, operation, receipt)

    def _authorize(self, control, args, uow):
        operation, payload = args["operation"], args["arguments"]
        if control.job.get("definition_ref_json", {}).get("gmail_operation") != operation:
            raise DomainError("forbidden", "Gmail job has no bound operation")
        app = control.service.app
        ctx = app.policy.context_for(control.job["initiated_by_principal_id"], project_id=None, review_project_id=None, uow=uow)
        tool = canonical(operation)
        app.authorize(ctx, app.registry.get(tool), (), uow, namespace="global")
        app.registry.bind_arguments(tool, payload)
        self.operations.access(ctx, uow)
        if tool in SENDING:
            from qorqut.background.approved_send import approved_send_plan
            plan = approved_send_plan(control.job, args, operation, uow)
            if plain(plan.arguments) != plain(payload):
                raise DomainError("forbidden", "Email payload differs from the owner-approved draft")

    @staticmethod
    def _pending(control, message):
        if control.job.get("attempts", 0) < MAX_ATTEMPTS:
            return ProgramPending(retry_after=RETRY_SECONDS)
        message += " after bounded recovery"
        if canonical((control.job.get("definition_ref_json") or {}).get("gmail_operation")) in SENDING:
            message += f" (request_id {control.job['id']}). {look_up('google_gmail').rstrip('.')}"
        raise DomainError("external_unconfirmed", message, retryable=False)

    def _receipt_result(self, control, operation, receipt):
        state = receipt.get("state")
        if state in {"uncertain", "prepared"}:
            return self._pending(control, "The Gmail action remains unconfirmed")
        if state == "failed":
            detail = (receipt.get("result") or {}).get("error") if isinstance(receipt.get("result"), dict) else None
            named = isinstance(detail, str) and _FAILURE_CODE.fullmatch(detail)
            raise DomainError("external_failed", "Gmail rejected the account action" + (f" ({detail})" if named else ""))
        if state == "completed":
            return ProgramResult(data={"operation": operation, "receipt": plain(receipt)})
        raise DomainError("external_result_invalid", "The email engine returned a non-terminal mutation receipt")

    @staticmethod
    def _validate_receipt(receipt, request_id, action, account_id=None, expected_digest=None):
        def refuse(what):
            raise DomainError("external_result_invalid", "The email engine returned " + what)

        if not isinstance(receipt, dict) or receipt.get("request_id") != request_id:
            refuse("an invalid mutation receipt")
        if receipt.get("action") != action:
            refuse("a receipt for another action")
        if account_id is not None and receipt.get("account_id") != account_id:
            refuse("a receipt for another account")
        digest = receipt.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            refuse("a receipt without a valid digest")
        if expected_digest is not None and digest != expected_digest:
            refuse("a receipt for another request")
        if receipt.get("state") not in {"prepared", "completed", "failed", "uncertain"}:
            refuse("an unknown mutation state")


def register(programs, operations) -> GmailMutationProgram:
    program = GmailMutationProgram(operations)
    programs.register(Program(PROGRAM, 1, SCHEMA, program.run, {}, (), (), global_capabilities=(CAPABILITY,),
                              scope_kinds=("global",), external=True, recover=program.recover, timeout_seconds=120,
                              routine_allowed=False, background_queue=QUEUE))
    return program
