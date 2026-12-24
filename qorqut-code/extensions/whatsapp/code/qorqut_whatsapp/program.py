"""Durable execution of one owner-approved personal WhatsApp message or file.

The job exists only because a ``whatsapp_send`` or ``whatsapp_send_file`` Signoff was approved by the owner and applied; this
program refuses any job that cannot be traced to exactly that Signoff, so a routine, a generic job or a forged definition
cannot send. It holds no approval logic of its own: it rechecks the agent, binding, account and approved plan, then submits
the message once, under a request ID derived from the job, to the connector (which reserves that ID durably before sending
and never resends a recorded one).

A file job names its approved file by its SHA-256 only. Before anything is submitted the sealed copy in the connector's
outbox is opened and hashed again; a missing or changed file fails the job with a fixed message and sends nothing. The
sealed copy is not deleted when the job ends: one file may be proposed to more than one chat, and every proposal names the
same copy. A new proposal is what removes outbox copies older than 14 days.

Recovery never creates a new request ID and never resubmits after an uncertain outcome: once the dispatch intent is
checkpointed, every later attempt only asks the connector for its receipt. An outcome that stays unknown ends the job as
``external_unconfirmed``; it is never reported as sent and never sent again by this program.
"""

from __future__ import annotations

import logging

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, plain

from .client import (ACCOUNT_REF, UnknownOutcome, check_receipt, media_fingerprint, payload_fingerprint,
                     request_id_for_job, validate_chat_id, validate_payload)
from .file_operations import Outbox, validate_job_file
from .media_send import validate_caption

OPERATION = "whatsapp_send"
FILE_OPERATION = "whatsapp_send_file"
ATTEMPTS = 8
FIELDS = {"scope", "account_ref", "chat_id", "text"}
FILE_FIELDS = {"scope", "account_ref", "chat_id", "file", "caption"}
NO_FILE = "file no longer available; propose again"
LOG = logging.getLogger(__name__)


class WhatsAppSendProgram:
    def __init__(self, operations):
        self.operations = operations

    def run(self, control, args):
        return self._dispatch(control, args)

    # The engine hands attempts after the first to ``recover``. Recovery here is decided by the durable dispatch intent,
    # never by the attempt count: an attempt that never reached the connector may still submit, one that did may not.
    recover = run

    @staticmethod
    def _shape(args):
        """``text``, ``file`` or None: exactly one of the two closed job shapes this program runs."""
        if set(args) == FIELDS and isinstance(args.get("text"), str):
            return "text"
        if set(args) == FILE_FIELDS and isinstance(args.get("file"), dict) and isinstance(args.get("caption"), str):
            return "file"
        return None

    def _dispatch(self, control, args):
        if self.operations is None:
            return self._pending(control, "Managed personal WhatsApp sending is not installed")
        if not isinstance(args, dict) or args.get("scope") != "global" or control.job["project_id"] is not None:
            raise DomainError("invalid_plan", "WhatsApp send job is malformed")
        shape = self._shape(args)
        if shape == "text":
            return self._text(control, args)
        if shape == "file":
            return self._file(control, args)
        raise DomainError("invalid_plan", "WhatsApp send job is malformed")

    # -- one plain-text message ---------------------------------------------------------------------------------------

    def _text(self, control, args):
        chat_id, text, account_ref = args["chat_id"], args["text"], args["account_ref"]
        validate_payload(chat_id, text)
        self._frozen_account(account_ref)
        request_id = request_id_for_job(control.job["id"])
        bind = dict(request_id=request_id, chat_id=chat_id, account_ref=account_ref,
                    fingerprint=payload_fingerprint(chat_id, text))
        stored = self._stored(control, bind, OPERATION)
        if stored is not None:
            return stored
        if control.saved("dispatch_intent") is not None:
            return self._recover(control, bind, OPERATION)
        settings, pending = self._authorized(control, args, OPERATION, request_id, bind)
        if pending is not None:
            return pending
        client = self.operations.client(settings)
        control.check()
        try:
            receipt = client.send(request_id, chat_id, text, account_ref)
        except UnknownOutcome:
            return self._pending(control, "The WhatsApp send outcome is not yet known")
        return self._settle(control, check_receipt(receipt, **bind), OPERATION)

    # -- one file -----------------------------------------------------------------------------------------------------

    def _file(self, control, args):
        chat_id, caption, account_ref = args["chat_id"], args["caption"], args["account_ref"]
        file = validate_job_file(args["file"])
        sha256, size = file["sha256"], file["size"]
        validate_chat_id(chat_id)
        validate_caption(caption)
        self._frozen_account(account_ref)
        outbox = Outbox(self.operations.paths)
        request_id = request_id_for_job(control.job["id"])
        bind = dict(request_id=request_id, chat_id=chat_id, account_ref=account_ref,
                    fingerprint=media_fingerprint(chat_id, file["kind"], sha256, file["name"], file["mime"], caption))
        stored = self._stored(control, bind, FILE_OPERATION)
        if stored is not None:
            self._try_record_file(control, args, stored.data["receipt"])
            return stored
        if control.saved("dispatch_intent") is not None:
            return self._recover(control, bind, FILE_OPERATION)
        # The approval covers this exact file: hand over nothing unless the sealed copy is still the approved one.
        if not outbox.verify(sha256, size):
            raise DomainError("file_unavailable", NO_FILE)
        settings, pending = self._authorized(control, args, FILE_OPERATION, request_id, bind)
        if pending is not None:
            return pending
        client = self.operations.client(settings)
        control.check()
        try:
            receipt = client.send_media(request_id, chat_id, file["kind"], sha256, file["name"], file["mime"],
                                        caption, account_ref)
        except UnknownOutcome:
            return self._pending(control, "The WhatsApp send outcome is not yet known")
        return self._settle(control, check_receipt(receipt, **bind), FILE_OPERATION, args)

    # -- the shared path before any dispatch ---------------------------------------------------------------------------

    @staticmethod
    def _frozen_account(account_ref):
        if not isinstance(account_ref, str) or ACCOUNT_REF.fullmatch(account_ref) is None:
            raise DomainError("invalid_plan", "WhatsApp send job has no frozen account identity")

    @staticmethod
    def _stored(control, bind, operation):
        """A saved receipt already settling this job, checked as durable input; None when there is none."""
        stored = control.saved("external_receipt")
        if stored is None:
            return None
        if (not isinstance(stored, dict) or stored.get("request_id") != bind["request_id"]
                or stored.get("account_ref") != bind["account_ref"] or stored.get("fingerprint") != bind["fingerprint"]
                or stored.get("state") != "accepted"):
            raise DomainError("external_result_invalid", "The saved WhatsApp receipt does not match this job")
        return ProgramResult(data={"operation": operation, "receipt": plain(stored)})

    def _authorized(self, control, args, operation, request_id, bind):
        """``(settings, None)`` with the dispatch intent recorded, or ``(None, pending)`` while nothing may be sent yet."""
        with control.service.database.read() as uow:
            settings = self._authorize(control, args, uow, operation)
        client = self.operations.client(settings)
        control.check()
        # Nothing has been attempted yet. A connector that is down or disconnected proves nothing was sent, so wait
        # without recording an intent; the submission itself is the only point of no return.
        try:
            account = client.account()
        except DomainError as exc:
            if exc.code == "operation_unavailable":
                return None, self._pending(control, "The personal WhatsApp connector is unavailable")
            raise
        if account["account_ref"] != args["account_ref"]:
            raise DomainError("forbidden", "The connected WhatsApp account differs from the approved account; nothing was sent")
        if not account["connected"]:
            return None, self._pending(control, "WhatsApp is disconnected")
        with control.service.database.transaction() as uow:
            control.checkpoint("dispatch_intent", {"request_id": request_id, "account_ref": bind["account_ref"],
                                                   "fingerprint": bind["fingerprint"]}, uow=uow)
        return settings, None

    def _recover(self, control, bind, operation):
        """After a dispatch intent: receipt-only. Never resubmits, whatever the connector or the clock says."""
        settings = self.operations.settings()
        if settings is None:
            return self._pending(control, "Managed personal WhatsApp sending is not installed")
        control.check()
        try:
            receipt = self.operations.client(settings).receipt(bind["request_id"], bind["account_ref"])
        except DomainError as exc:
            if exc.code == "operation_unavailable":
                return self._pending(control, "The WhatsApp receipt lookup is unavailable")
            raise
        if receipt is None:
            return self._pending(control, "The WhatsApp send has no durable connector receipt")
        return self._settle(control, check_receipt(receipt, **bind), operation, control.job["arguments_json"])

    def _record_file(self, control, args, receipt):
        from qorqut.background.approved_send import approved_send_plan
        from .sent import record
        with control.service.database.read() as uow:
            plan = approved_send_plan(control.job, args, FILE_OPERATION, uow)
            source = plain(plan.arguments["source"])
        record(self.operations.paths, receipt, args["chat_id"], args["file"], source)

    def _try_record_file(self, control, args, receipt):
        try:
            self._record_file(control, args, receipt)
        except Exception:
            LOG.warning("Could not record an accepted WhatsApp file send")

    def _settle(self, control, receipt, operation, args=None):
        if receipt["state"] == "accepted":
            control.checkpoint("external_receipt", receipt)
            if operation == FILE_OPERATION:
                self._try_record_file(control, args, receipt)
            return ProgramResult(data={"operation": operation, "receipt": receipt})
        return self._pending(control, "The WhatsApp send outcome is unconfirmed")

    @staticmethod
    def _pending(control, message):
        if control.job.get("attempts", 0) >= ATTEMPTS:
            raise DomainError("external_unconfirmed", message + " after bounded recovery; it was not repeated", retryable=False)
        return ProgramPending(retry_after=15)

    def _authorize(self, control, args, uow, operation):
        """Recheck, immediately before any dispatch, everything the approval relied on."""
        job = control.job
        denied = DomainError("forbidden", "This WhatsApp send job is not backed by an approved owner Signoff")
        marker = (job.get("definition_ref_json") or {}).get(operation)
        if marker != {"operation": operation, "agent_id": job.get("initiated_by_principal_id")}:
            raise denied
        app = control.service.app
        context = app.policy.context_for(job["initiated_by_principal_id"], project_id=None, review_project_id=None, uow=uow)
        app.authorize(context, app.registry.get(operation), (), uow, namespace="global")
        settings = self.operations._access(context, uow)
        if settings["account_ref"] != args["account_ref"]:
            raise DomainError("forbidden", "The personal WhatsApp installation changed since approval; nothing was sent")
        self._approved(job, args, uow, denied, operation)
        return settings

    @staticmethod
    def _approved(job, args, uow, denied, operation):
        from qorqut.background.approved_send import approved_send_plan
        plan = approved_send_plan(job, args, operation, uow)
        if plan.arguments.get("chat_id") != args["chat_id"]:
            raise denied
        if operation == FILE_OPERATION:
            if (plan.arguments.get("expected_sha256") != args["file"]["sha256"]
                    or plan.arguments.get("send_as") != args["file"]["kind"]
                    or plan.arguments.get("caption", "") != args["caption"]):
                raise denied
        elif plan.arguments.get("text") != args["text"]:
            raise denied