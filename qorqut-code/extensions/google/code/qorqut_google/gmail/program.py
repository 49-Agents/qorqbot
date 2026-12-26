"""Durable, at-most-once execution of one named Gmail account mutation.

A copy, for Gmail, of the Fastmail extension's mutation program. The queued job's id is the engine's request id. The program
records its dispatch intent durably *before* the single POST, and from then on only ever reads the engine's receipt: a restart,
a timeout or a lost response never posts the action again (a send is never retried, whatever the error). A receipt in
``prepared`` or ``uncertain`` state keeps the job pending; after a bounded number of attempts the job ends as
``external_unconfirmed`` for the owner to inspect, never as a guess of success or failure.

Before the intent is recorded, a disconnected Gmail or a connection to another account ends the job at once as a plain,
definite refusal: nothing was sent."""

from __future__ import annotations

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
# Engine and configuration conditions that mean "not reached or not answered", never "refused".
PENDING_CODES = frozenset({"operation_unavailable", "email_unavailable", "provider_unavailable"})
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["scope", "account_id", "operation", "arguments"],
          "properties": {"scope": {"const": "global"}, "account_id": {"type": "string", "minLength": 1, "maxLength": 200},
                         "source_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                         # The program's frozen definition lists the operation under the name the tool had before it was renamed: a job
                         # queued then, or a plan frozen then, names that. Changing this changes the program's digest, and a job
                         # whose definition digest differs is refused at dispatch.
                         "operation": {"enum": sorted(job_operation(name) for name in MUTATIONS)}, "arguments": {"type": "object"}}}
_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class GmailMutationProgram:
    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        return self._dispatch(control, args, recover=False)

    def recover(self, control, args):
        return self._dispatch(control, args, recover=True)

    def _dispatch(self, control, args, *, recover):
        if args.get("scope") != "global" or control.project_id:
            raise DomainError("invalid_plan", "Gmail mutation job has an invalid scope")
        account_id = args.get("account_id")
        operation, payload = args.get("operation"), args.get("arguments")
        if not isinstance(account_id, str) or not account_id:
            raise DomainError("invalid_plan", "Gmail mutation job has no frozen account identity")
        if not isinstance(operation, str) or not isinstance(payload, dict) or operation not in ACTIONS:
            raise DomainError("invalid_plan", "Gmail mutation job is malformed or names an unknown operation")
        action = ACTIONS[operation]
        with control.service.database.read() as uow:
            self._authorize(control, args, uow)
        client = self.operations.gmail
        intent = control.saved("dispatch_intent")
        connection = client.connection()
        if connection is None or connection["account_id"] != account_id:
            if intent is None:
                raise self._not_sent(connection is not None)
            return self._pending(control, "Gmail is not connected to the approved account")
        if intent is not None:
            recover = True
        request, expected_digest = None, (intent or {}).get("digest")
        if not recover:
            # The files are the fixed copies the owner saw; a copy that is gone or changed stops the send before anything.
            files = job_files(control.job, payload) if payload.get("attachments") else []
            request = {**native_payload(payload, self.operations.outbox.engine_attachments(files) if files else ()),
                       "account_id": account_id}
            expected_digest = action_digest(control.job["id"], action, request)
        receipt = control.saved("external_receipt")
        # Pending provider states are not completion receipts: re-read the engine ledger so a late completion is observed.
        if isinstance(receipt, dict) and receipt.get("state") in {"prepared", "uncertain"}:
            receipt, recover = None, True
        if receipt is None:
            control.check()
            if recover:
                try:
                    receipt = client.receipt(control.job["id"])
                except DomainError as exc:
                    if exc.code in PENDING_CODES:
                        return self._pending(control, "The Gmail receipt lookup is unavailable")
                    raise
                if receipt is None:
                    return self._pending(control, "The Gmail action has no durable receipt")
                saved = intent or {}
                self._validate_receipt(receipt, control.job["id"], action, saved.get("account_id", account_id), expected_digest)
                return self._receipt_result(control, operation, receipt)
            if canonical(operation) == 'google_gmail_forward' and args.get('source_digest') != canonical_hash(forward_source(client, payload['forward_message_id'])):
                raise DomainError('invalid_plan', 'The forwarded message differs from the approved content')
            with control.service.database.transaction() as uow:
                control.checkpoint("dispatch_intent", {"operation": operation, "action": action, "account_id": account_id,
                                                       "digest": expected_digest}, uow=uow)
            try:
                receipt = client.mutation(control.job["id"], action, request)
            except DomainError as exc:
                if exc.code in PENDING_CODES:
                    return self._pending(control, "The Gmail action dispatch is unconfirmed")
                raise
            self._validate_receipt(receipt, control.job["id"], action, account_id, expected_digest)
            if receipt.get("state") in {"completed", "failed"}:
                control.checkpoint("external_receipt", plain(receipt))
        else:
            # A terminal checkpoint is durable input but still external data: rebind it to this job and action.
            self._validate_receipt(receipt, control.job["id"], action, account_id, expected_digest)
        return self._receipt_result(control, operation, receipt)

    def _authorize(self, control, args, uow):
        """The initiating principal's current authority over exactly this operation and these arguments, rechecked at run."""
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
                raise DomainError('forbidden', 'Email payload differs from the owner-approved draft')

    @staticmethod
    def _pending(control, message):
        if control.job.get("attempts", 0) >= MAX_ATTEMPTS:
            message += " after bounded recovery"
            if canonical((control.job.get("definition_ref_json") or {}).get("gmail_operation")) in SENDING:
                message += f" (request_id {control.job['id']}). {look_up('google_gmail').rstrip('.')}"
            raise DomainError("external_unconfirmed", message, retryable=False)
        return ProgramPending(retry_after=RETRY_SECONDS)

    @staticmethod
    def _not_sent(connected):
        """Nothing was dispatched yet and nothing can be: a definite, plain refusal rather than an unconfirmed outcome."""
        return DomainError("operation_unavailable", ("The connected Gmail account is not the one this was approved for"
                                                    if connected else NOT_CONNECTED) + "; nothing was sent", retryable=False)

    def _receipt_result(self, control, operation, receipt):
        state = receipt.get("state")
        if state in {"uncertain", "prepared"}:
            return self._pending(control, "The Gmail action remains unconfirmed")
        if state == "failed":
            detail = (receipt.get("result") or {}).get("error") if isinstance(receipt.get("result"), dict) else None
            raise DomainError("external_failed", "Gmail rejected the account action"
                              + (f" ({detail})" if isinstance(detail, str) and _FAILURE_CODE.fullmatch(detail) else ""))
        if state == "completed":
            return ProgramResult(data={"operation": operation, "receipt": plain(receipt)})
        raise DomainError("external_result_invalid", "The email engine returned a non-terminal mutation receipt")

    @staticmethod
    def _validate_receipt(receipt, request_id, action, account_id=None, expected_digest=None):
        if not isinstance(receipt, dict) or receipt.get("request_id") != request_id:
            raise DomainError("external_result_invalid", "The email engine returned an invalid mutation receipt")
        if receipt.get("action") != action:
            raise DomainError("external_result_invalid", "The email engine returned a receipt for another action")
        if account_id is not None and receipt.get("account_id") != account_id:
            raise DomainError("external_result_invalid", "The email engine returned a receipt for another account")
        digest = receipt.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise DomainError("external_result_invalid", "The email engine returned a receipt without a valid digest")
        if expected_digest is not None and digest != expected_digest:
            raise DomainError("external_result_invalid", "The email engine returned a receipt for another request")
        if receipt.get("state") not in {"prepared", "completed", "failed", "uncertain"}:
            raise DomainError("external_result_invalid", "The email engine returned an unknown mutation state")


def register(programs, operations) -> GmailMutationProgram:
    """Register the one named program on the open program registry (global scope, external, recoverable, never a routine)."""
    program = GmailMutationProgram(operations)
    programs.register(Program(PROGRAM, 1, SCHEMA, program.run, {}, (), (), global_capabilities=(CAPABILITY,),
                              scope_kinds=("global",), external=True, recover=program.recover, timeout_seconds=120,
                              routine_allowed=False, background_queue=QUEUE))
    return program
