from __future__ import annotations

import logging

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, plain

from .client import (ACCOUNT_REF, UnknownOutcome, check_receipt, media_fingerprint, payload_fingerprint,
                     request_id_for_job, validate_chat_id, validate_payload)
from .file_operations import OPERATION as FILE_OPERATION, NO_FILE, Outbox, validate_job_file
from .media_send import validate_caption
from .operations import OPERATION

ATTEMPTS = 8
FIELDS = {"scope", "account_ref", "chat_id", "text"}
FILE_FIELDS = {"scope", "account_ref", "chat_id", "file", "caption"}
MALFORMED = "WhatsApp send job is malformed"
NOT_INSTALLED = "Managed personal WhatsApp sending is not installed"
LOG = logging.getLogger(__name__)


class WhatsAppSendProgram:
    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        if self.operations is None:
            return self._pending(control, NOT_INSTALLED)
        if not isinstance(args, dict) or args.get("scope") != "global" or control.job["project_id"] is not None:
            raise DomainError("invalid_plan", MALFORMED)
        if args.keys() == FIELDS and isinstance(args["text"], str):
            operation = OPERATION
        elif args.keys() == FILE_FIELDS and isinstance(args["file"], dict) and isinstance(args["caption"], str):
            operation = FILE_OPERATION
        else:
            raise DomainError("invalid_plan", MALFORMED)
        sends_file = operation == FILE_OPERATION
        chat_id, account_ref = args["chat_id"], args["account_ref"]
        if sends_file:
            file, caption = validate_job_file(args["file"]), args["caption"]
            validate_chat_id(chat_id)
            validate_caption(caption)
        else:
            text = args["text"]
            validate_payload(chat_id, text)
        if not isinstance(account_ref, str) or ACCOUNT_REF.fullmatch(account_ref) is None:
            raise DomainError("invalid_plan", "WhatsApp send job has no frozen account identity")
        request_id = request_id_for_job(control.job["id"])
        fingerprint = (media_fingerprint(chat_id, file["kind"], file["sha256"], file["name"], file["mime"], caption)
                       if sends_file else payload_fingerprint(chat_id, text))
        bind = dict(request_id=request_id, chat_id=chat_id, account_ref=account_ref, fingerprint=fingerprint)
        identity = {"request_id": request_id, "account_ref": account_ref, "fingerprint": fingerprint}
        stored = control.saved("external_receipt")
        if stored is not None:
            if (not isinstance(stored, dict) or any(stored.get(key) != value for key, value in identity.items())
                    or stored.get("state") != "accepted"):
                raise DomainError("external_result_invalid", "The saved WhatsApp receipt does not match this job")
            return self._done(control, args, operation, plain(stored))
        # After a recorded intent only the receipt is asked for, whatever the attempt count.
        if control.saved("dispatch_intent") is not None:
            return self._recover(control, args, operation, bind)
        if sends_file and not Outbox(self.operations.paths).verify(file["sha256"], file["size"]):
            raise DomainError("file_unavailable", NO_FILE)

        with control.service.database.read() as uow:
            settings = self._authorize(control, args, uow, operation)
        client = self.operations.client(settings)
        control.check()
        try:
            account = client.account()
        except DomainError as problem:
            if problem.code != "operation_unavailable":
                raise
            return self._pending(control, "The personal WhatsApp connector is unavailable")
        if account["account_ref"] != account_ref:
            raise DomainError("forbidden",
                              "The connected WhatsApp account differs from the approved account; nothing was sent")
        if not account["connected"]:
            return self._pending(control, "WhatsApp is disconnected")
        with control.service.database.transaction() as uow:
            control.checkpoint("dispatch_intent", identity, uow=uow)

        client = self.operations.client(settings)
        control.check()
        try:
            if sends_file:
                receipt = client.send_media(request_id, chat_id, file["kind"], file["sha256"], file["name"],
                                            file["mime"], caption, account_ref)
            else:
                receipt = client.send(request_id, chat_id, text, account_ref)
        except UnknownOutcome:
            return self._pending(control, "The WhatsApp send outcome is not yet known")
        return self._settle(control, args, operation, check_receipt(receipt, **bind))

    recover = run

    def _recover(self, control, args, operation, bind):
        settings = self.operations.settings()
        if settings is None:
            return self._pending(control, NOT_INSTALLED)
        control.check()
        try:
            receipt = self.operations.client(settings).receipt(bind["request_id"], bind["account_ref"])
        except DomainError as problem:
            if problem.code != "operation_unavailable":
                raise
            return self._pending(control, "The WhatsApp receipt lookup is unavailable")
        if receipt is None:
            return self._pending(control, "The WhatsApp send has no durable connector receipt")
        return self._settle(control, args, operation, check_receipt(receipt, **bind))

    def _settle(self, control, args, operation, receipt):
        if receipt["state"] != "accepted":
            return self._pending(control, "The WhatsApp send outcome is unconfirmed")
        control.checkpoint("external_receipt", receipt)
        return self._done(control, args, operation, receipt)

    def _done(self, control, args, operation, receipt):
        if operation == FILE_OPERATION:
            try:
                from qorqut.background.approved_send import approved_send_plan
                from .sent import record
                with control.service.database.read() as uow:
                    source = plain(approved_send_plan(control.job, args, operation, uow).arguments["source"])
                record(self.operations.paths, receipt, args["chat_id"], args["file"], source)
            except Exception:
                LOG.warning("Could not record an accepted WhatsApp file send")
        return ProgramResult(data={"operation": operation, "receipt": receipt})

    @staticmethod
    def _pending(control, message):
        if control.job.get("attempts", 0) >= ATTEMPTS:
            raise DomainError("external_unconfirmed", message + " after bounded recovery; it was not repeated",
                              retryable=False)
        return ProgramPending(retry_after=15)

    def _authorize(self, control, args, uow, operation):
        job = control.job
        denied = DomainError("forbidden", "This WhatsApp send job is not backed by an approved owner Signoff")
        marker = (job.get("definition_ref_json") or {}).get(operation)
        if marker != {"operation": operation, "agent_id": job.get("initiated_by_principal_id")}:
            raise denied
        app = control.service.app
        context = app.policy.context_for(job["initiated_by_principal_id"], project_id=None, review_project_id=None,
                                         uow=uow)
        app.authorize(context, app.registry.get(operation), (), uow, namespace="global")
        settings = self.operations._access(context, uow)
        if settings["account_ref"] != args["account_ref"]:
            raise DomainError("forbidden", "The personal WhatsApp installation changed since approval; nothing was sent")
        from qorqut.background.approved_send import approved_send_plan
        approved = approved_send_plan(job, args, operation, uow).arguments
        if operation == FILE_OPERATION:
            same = (approved.get("expected_sha256") == args["file"]["sha256"]
                    and approved.get("send_as") == args["file"]["kind"]
                    and approved.get("caption", "") == args["caption"])
        else:
            same = approved.get("text") == args["text"]
        if not same or approved.get("chat_id") != args["chat_id"]:
            raise denied
        return settings
