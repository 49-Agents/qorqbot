"""fastmail.account_mutation: posts one action at most once; after the recorded intent it only reads the receipt."""

import re

from qorqut.outbound_files.mail import job_files
from qorqut.signoffs.mail_state import look_up
from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_hash, plain

from .client import action_digest, engine_invalid
from .operations import ACTIONS, CAPABILITY, MUTATIONS, PROGRAM, SENDING, forward_source, native_payload

MAX_ATTEMPTS = 8
RETRY_SECONDS = 15
# "Not reached or not answered", never "refused".
PENDING_CODES = frozenset({"operation_unavailable", "provider_unavailable"})
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["scope", "account_id", "operation", "arguments"],
          "properties": {"scope": {"const": "global"}, "account_id": {"type": "string", "minLength": 1, "maxLength": 200},
                         "source_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                         "operation": {"enum": sorted(MUTATIONS)}, "arguments": {"type": "object"}}}


class FastmailMutationProgram:
    def __init__(self, provider):
        self.provider = provider

    def run(self, control, args):
        return self._dispatch(control, args, False)

    def recover(self, control, args):
        return self._dispatch(control, args, True)

    def _dispatch(self, control, args, recover):
        if args.get("scope") != "global" or control.project_id:
            raise DomainError("invalid_plan", "Fastmail mutation job has an invalid scope")
        account_id, operation, payload = (args.get(key) for key in ("account_id", "operation", "arguments"))
        if not isinstance(account_id, str) or not account_id:
            raise DomainError("invalid_plan", "Fastmail mutation job has no frozen account identity")
        if not isinstance(operation, str) or not isinstance(payload, dict) or operation not in ACTIONS:
            raise DomainError("invalid_plan", "Fastmail mutation job is malformed or names an unknown operation")
        action = ACTIONS[operation]
        with control.service.database.read() as uow:
            self._authorize(control, args, uow)
        client = self.provider.client()
        try:
            client.account_id()
        except DomainError as exc:
            if exc.code not in PENDING_CODES:
                raise
            if control.saved("dispatch_intent") is not None:
                return self._pending(control, "Fastmail is not connected")
            if control.job.get("attempts", 0) >= MAX_ATTEMPTS:
                raise DomainError("provider_unavailable", "Fastmail is not connected; nothing was sent", retryable=False)
            return ProgramPending(retry_after=RETRY_SECONDS)
        account_id = client.engine_account(account_id)
        intent = control.saved("dispatch_intent")
        recover = recover or intent is not None
        job_id, request, digest = control.job["id"], None, (intent or {}).get("digest")
        if not recover:
            files = job_files(control.job, payload) if payload.get("attachments") else []
            attached = control.service.app.fastmail.outbox.engine_attachments(files) if files else ()
            request = {**native_payload(payload, attached), "account_id": account_id}
            digest = action_digest(job_id, action, request)
        receipt = control.saved("external_receipt")
        if isinstance(receipt, dict) and receipt.get("state") in {"prepared", "uncertain"}:
            receipt, recover = None, True
        fetched = receipt is None
        if fetched:
            control.check()
            if not recover:
                if (operation == "fastmail_forward" and args.get("source_digest")
                        != canonical_hash(forward_source(client, payload["forward_message_id"]))):
                    raise DomainError("invalid_plan", "The forwarded message differs from the approved content")
                with control.service.database.transaction() as uow:
                    control.checkpoint("dispatch_intent", {"operation": operation, "action": action,
                                                           "account_id": account_id, "digest": digest}, uow=uow)
            try:
                receipt = client.receipt(job_id) if recover else client.mutation(job_id, action, request)
            except DomainError as exc:
                if exc.code not in PENDING_CODES:
                    raise
                return self._pending(control, "The Fastmail receipt lookup is unavailable" if recover
                                     else "The Fastmail action dispatch is unconfirmed")
            if recover:
                if receipt is None:
                    return self._pending(control, "The Fastmail action has no durable receipt")
                account_id = client.engine_account((intent or {}).get("account_id", account_id))
        self._validate_receipt(receipt, job_id, action, account_id, digest)
        if fetched and not recover and receipt.get("state") in {"completed", "failed"}:
            control.checkpoint("external_receipt", plain(receipt))
        return self._receipt_result(control, operation, receipt)

    @staticmethod
    def _authorize(control, args, uow):
        operation, payload = args["operation"], args["arguments"]
        if control.job.get("definition_ref_json", {}).get("fastmail_operation") != operation:
            raise DomainError("forbidden", "Fastmail job has no bound operation")
        app = control.service.app
        ctx = app.policy.context_for(control.job["initiated_by_principal_id"], project_id=None, review_project_id=None,
                                     uow=uow)
        app.authorize(ctx, app.registry.get(operation), (), uow, namespace="global")
        app.registry.bind_arguments(operation, payload)
        app.fastmail.access(ctx, uow)
        if operation in SENDING:
            from qorqut.background.approved_send import approved_send_plan
            if plain(approved_send_plan(control.job, args, operation, uow).arguments) != plain(payload):
                raise DomainError("forbidden", "Email payload differs from the owner-approved draft")

    @staticmethod
    def _pending(control, message):
        if control.job.get("attempts", 0) >= MAX_ATTEMPTS:
            message += " after bounded recovery"
            if (control.job.get("definition_ref_json") or {}).get("fastmail_operation") in SENDING:
                message += f" (request_id {control.job['id']}). {look_up('fastmail').rstrip('.')}"
            raise DomainError("external_unconfirmed", message, retryable=False)
        return ProgramPending(retry_after=RETRY_SECONDS)

    def _receipt_result(self, control, operation, receipt):
        state = receipt.get("state")
        if state in {"uncertain", "prepared"}:
            return self._pending(control, "The Fastmail action remains unconfirmed")
        if state == "failed":
            raise DomainError("external_failed", "Fastmail rejected the account action")
        if state == "completed":
            return ProgramResult(data={"operation": operation, "receipt": plain(receipt)})
        raise engine_invalid("a non-terminal mutation receipt")

    @staticmethod
    def _validate_receipt(receipt, request_id, action, account_id=None, expected_digest=None):
        if not isinstance(receipt, dict) or receipt.get("request_id") != request_id:
            raise engine_invalid("an invalid mutation receipt")
        if receipt.get("action") != action:
            raise engine_invalid("a receipt for another action")
        if account_id is not None and receipt.get("account_id") != account_id:
            raise engine_invalid("a receipt for another account")
        digest = receipt.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise engine_invalid("a receipt without a valid digest")
        if expected_digest is not None and digest != expected_digest:
            raise engine_invalid("a receipt for another request")
        if receipt.get("state") not in {"prepared", "completed", "failed", "uncertain"}:
            raise engine_invalid("an unknown mutation state")


def register(programs, provider):
    from qorqut_operations.background.programs import Program

    program = FastmailMutationProgram(provider)
    programs.register(Program(PROGRAM, 1, SCHEMA, program.run, {}, (), (), global_capabilities=(CAPABILITY,),
                              scope_kinds=("global",), external=True, recover=program.recover, timeout_seconds=120,
                              routine_allowed=False, background_queue="email"))
    return program
