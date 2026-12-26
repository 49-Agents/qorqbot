from qorqut_agentic.behavior.tool_help import text as instruction_text

import base64
from functools import cached_property
import json
from urllib.parse import quote

from qorqut.background.unconfirmed_send import unconfirmed_send_fields
from qorqut.outbound_files.mail import (Outbox, attachments_schema, check_size, complete_attachment_sources, job_files,
                                        refuse_inline)
from qorqut.signoffs.mail_state import mail_job, mail_result, repeat_facts
from qorqut.signoffs.recipients import mail_facts
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import TEXT, PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, canonical_hash, plain

from .client import MAX_ATTACHMENT_CHUNK, engine_invalid
from .readable import FORMATS, readable, short_links

CAPABILITY = "manage_fastmail"
PROGRAM = "fastmail.account_mutation"
MAX_RESULT_BYTES = 12 * 1024 * 1024


def _string(maximum, minimum=None, **extra):
    return {"type": "string", **({} if minimum is None else {"minLength": minimum}), "maxLength": maximum, **extra}


def _integer(minimum, maximum=None):
    return {"type": "integer", "minimum": minimum, **({} if maximum is None else {"maximum": maximum})}


_ACCOUNT = _string(255, 1, pattern=r"^[A-Za-z0-9_-]+$",
                   description=instruction_text('operations-the-fastmail-account-id-reported-by-fastmail-capabilities'))
_REF = _string(255, 1, pattern=r"^[A-Za-z0-9_.:@/-]+$")
_KEYWORDS = {"type": "array", "maxItems": 20, "uniqueItems": True, "items": _string(64, 1, pattern=r"^\$?[A-Za-z0-9_-]+$")}
_ADDRESS = _string(254, 3, pattern=r"^[A-Za-z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Za-z0-9.-]+$")
_FLAG = {"type": "boolean"}
_NAME = _string(100, 1)
_EXPECTED = {"expected_state": _string(200, 1)}
_COMPOSE_FIELDS = {
    "account_id": _ACCOUNT,
    "identity_id": {**_REF, "description": instruction_text('operations-an-identity-id-from-fastmail-identities-list-its')},
    "from_address": _ADDRESS,
    "to": {"type": "array", "minItems": 1, "maxItems": 50, "items": _ADDRESS},
    "cc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "bcc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "subject": _string(998, 1),
    "body": _string(50_000, 1),
    "attachments": attachments_schema("At most 20 MiB together, forwarded files included.")}
_COMPOSE_REQUIRED = ("account_id", "identity_id", "from_address", "to", "subject", "body")
_VACATION = schema({"id": _REF, "isEnabled": _FLAG, "fromDate": TEXT, "toDate": TEXT,
                    "subject": _string(998), "textBody": _string(50_000)})
_MASKED_EMAIL = schema({"id": _REF, "state": {"type": "string", "enum": ["enabled", "disabled"]},
                        "description": _string(255), "forDomain": _string(255, pattern=r"^[A-Za-z0-9.-]+$"),
                        "url": _string(2000), "emailPrefix": _string(64, pattern=r"^[A-Za-z0-9._+-]+$")})
_BODY_FORMAT = {"type": "string", "enum": list(FORMATS), "default": "short_links"}

READS = {
    "fastmail_capabilities_get": (schema(), instruction_text('operations-the-configured-fastmail-account-its-id-supported-actions')),
    "fastmail_identities_list": (schema(), instruction_text('operations-the-account-s-sending-identities-id-name-email')),
    "fastmail_folders_list": (schema(), instruction_text('operations-the-account-s-folders-with-their-ids-and')),
    "fastmail_messages_search": (schema({
        "q": TEXT, "from": _ADDRESS, "to": _ADDRESS, "subject": TEXT, "in_mailbox": _REF, "has_keyword": _string(64, 1),
        "before": TEXT, "after": TEXT, "limit": _integer(1, 100), "position": _integer(0)}),
        instruction_text('operations-search-messages-in-the-account-at-most-100')),
    "fastmail_message_get": (schema({"account_id": _ACCOUNT, "message_id": _REF, "body_format": _BODY_FORMAT}, ("message_id",)),
                             instruction_text('operations-read-one-message-with-its-expected-state-optional')),
    "fastmail_thread_get": (schema({"account_id": _ACCOUNT, "thread_id": _REF, "limit": _integer(1, 100),
                                    "position": _integer(0), "body_format": _BODY_FORMAT}, ("thread_id",)),
                            instruction_text('operations-read-one-thread-page-at-most-100-messages')),
    "fastmail_attachment_get": (schema({"attachment_id": _REF, "message_id": _REF, "offset": _integer(0),
                                        "limit": _integer(1, MAX_ATTACHMENT_CHUNK)}, ("attachment_id", "message_id")),
                                instruction_text('operations-read-one-attachment-range-at-most-5-mib')),
    "fastmail_receipt_get": (schema({"request_id": _REF}, ("request_id",)),
                             instruction_text('operations-look-up-a-mutation-by-its-request-id')
                             + " For a mail, `mail` says: draft saved, queued, sent (sent_id), failed, cancelled or not known."),
}


def _account_schema(fields, *required, expected=False):
    if expected:
        fields, required = {**fields, **_EXPECTED}, (*required, "expected_state")
    return schema({"account_id": _ACCOUNT, **fields}, ("account_id", *required))


def _draft_schema(extra, *required):
    return schema({**_COMPOSE_FIELDS, **extra}, (*_COMPOSE_REQUIRED, *required))


_REPLY = {"reply_message_id": _REF}
_FORWARD = {"forward_message_id": _REF}
# tool -> (schema, engine action, description)
MUTATIONS = {
    "fastmail_message_update": (_account_schema(
        {"message_id": _REF, "add_keywords": _KEYWORDS, "remove_keywords": _KEYWORDS, "move_to_folder_id": _REF,
         "trash": _FLAG, "restore": _FLAG, "seen": _FLAG, "flagged": _FLAG, "answered": _FLAG}, "message_id", expected=True),
        "message_update", instruction_text('operations-mark-move-trash-or-restore-one-message-ordinary')),
    "fastmail_message_delete": (_account_schema({"message_id": _REF}, "message_id", expected=True), "message_delete",
                                instruction_text('operations-delete-one-message-the-delete-itself-is-a')),
    "fastmail_folder_create": (_account_schema({"name": _NAME}, "name"), "folder_create",
                               instruction_text('operations-create-a-folder')),
    "fastmail_folder_update": (_account_schema({"folder_id": _REF, "name": _NAME}, "folder_id", "name", expected=True),
                               "folder_update", instruction_text('operations-rename-a-folder')),
    "fastmail_folder_delete": (_account_schema({"folder_id": _REF}, "folder_id", expected=True), "folder_delete",
                               instruction_text('operations-delete-a-folder')),
    "fastmail_draft_create": (_draft_schema({**_REPLY, **_FORWARD}), "create_draft",
                              instruction_text('operations-save-a-draft-from-a-real-account-identity')),
    "fastmail_draft_update": (_draft_schema({"message_id": _REF, **_REPLY, **_FORWARD, **_EXPECTED},
                                            "message_id", "expected_state"),
                              "update_draft", instruction_text('operations-replace-one-draft-s-content-nothing-is-sent')),
    "fastmail_send": (_draft_schema({}), "send", instruction_text('operations-send-a-new-message-from-a-real-account')),
    "fastmail_reply": (_draft_schema(_REPLY, "reply_message_id"), "send",
                       instruction_text('operations-send-a-reply-to-one-message-from-a')),
    "fastmail_forward": (_draft_schema(_FORWARD, "forward_message_id"), "send",
                         instruction_text('operations-forward-one-message-with-its-original-body-and')),
    "fastmail_vacation_set": (_account_schema({"vacation": _VACATION}, "vacation"), "vacation_set",
                              instruction_text('operations-set-the-account-s-vacation-responder-if-the')),
    "fastmail_masked_email_set": (_account_schema({"masked_email": _MASKED_EMAIL}, "masked_email"), "masked_email_set",
                                  instruction_text('operations-create-or-update-a-masked-email-if-the')),
}
SENDING = frozenset({"fastmail_send", "fastmail_reply", "fastmail_forward"})
COMPOSING = SENDING | {"fastmail_draft_create", "fastmail_draft_update"}
ACTIONS = {name: entry[1] for name, entry in MUTATIONS.items()}
EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
# Only the account check of these needs the store, so no unit stays open while the engine answers.
OUTSIDE_READS = frozenset({"fastmail_capabilities_get", "fastmail_identities_list", "fastmail_messages_search",
                           "fastmail_message_get"})


def catalog_entries():
    return (*(CatalogEntry(name, False, "read", EXPOSURE, False) for name in READS),
            *(CatalogEntry(name, name in SENDING, "compound", EXPOSURE, False, proof=name in SENDING)
              for name in MUTATIONS))


def mail_reference(account_id, message_id):
    # Escaped like JavaScript encodeURIComponent.
    return {"type": "email", "id": ":".join(("fastmail", *(quote(part, safe="!*'()") for part in (account_id, message_id))))}


def native_payload(payload, attachments=()):
    result = dict(payload)
    result.pop("account_id", None)
    if result.get("attachments"):
        result["attachments"] = list(attachments)
    return result


def forward_source(client, message_id):
    response = client.message(message_id)
    message = response.get("message") if isinstance(response, dict) else None
    if not (isinstance(message, dict) and message.get("id") == message_id and message.get("bodyTruncated") is False
            and isinstance(message.get("subject"), str)
            and isinstance(body := message.get("body"), dict) and isinstance(body.get("content"), str)
            and isinstance(sender := message.get("from"), dict) and isinstance(sender.get("emailAddress"), dict)
            and isinstance(files := message.get("attachments"), list)
            and all(isinstance(item, dict) and isinstance(item.get("name"), str) for item in files)):
        raise DomainError("invalid_plan", "The complete forwarded message is unavailable")
    return {key: message.get(key) for key in ("id", "from", "subject", "body", "attachments")}


def _forbidden(message):
    return DomainError("forbidden", message)


def account_authority(ctx, uow, resolver):
    from qorqut.agents.session_access import is_session

    if ctx.project_id is not None or CAPABILITY not in ctx.global_capabilities:
        raise _forbidden("Fastmail requires the explicit Global account grant")
    installation = uow.repository("installation").get("service")
    if ctx.principal_kind == "human":
        if not installation or installation["owner_principal_id"] != ctx.principal_id:
            raise _forbidden("The Fastmail account belongs to the installation owner")
        return
    if ctx.principal_kind != "agent":
        raise _forbidden("The Fastmail account is available only to the owner or an authorized global agent")
    if not installation:
        raise _forbidden("Installation identity is unavailable")
    # The capability alone is not enough; the role comes from the stored profile, never from the caller.
    profile, _ = resolver.profile(ctx.principal, connection=uow.connection)
    from qorqut.management import ManagementService

    coordinator = profile.data["role"]["id"] == "ordubashy" and ManagementService._coordinator(uow) == ctx.principal_id
    if (profile.data["status"] != "active" or profile.scope.kind != "ecosystem"
            or not (coordinator or is_session(uow.connection, ctx.principal_id))):
        raise _forbidden("Fastmail requires the configured ecosystem Ordubashy or a session started with it")


def check_sender(identities, identity_id, from_address):
    identity = next((item for item in identities if isinstance(item, dict) and item.get("id") == identity_id), None)
    if identity is None:
        raise DomainError("fastmail_sender_identity_denied", "identity_id is not an identity of this Fastmail account")
    if str(identity.get("email", "")).lower() != from_address.lower():
        raise DomainError("fastmail_sender_identity_mismatch", "from_address does not match the email of the chosen identity")
    if identity.get("bcc") or identity.get("replyTo"):
        raise DomainError("fastmail_sender_identity_denied", "This identity has an automatic Bcc or Reply-To and cannot be used")
    return identity


def _job_change(plan):
    return next(change for change in plan.changes if change.resource.resource_type == "jobs")


class FastmailOperations:
    def __init__(self, runtime, provider):
        self.runtime, self.provider = runtime, provider
        self.programs = runtime.programs

    @cached_property
    def outbox(self):
        return Outbox.of(self.runtime, "fastmail")

    def access(self, ctx, uow):
        account_authority(ctx, uow, self.runtime.resolver)

    def client(self):
        return self.provider.client()

    def account(self, client, wanted=None):
        capabilities = client.capabilities()
        account_id = capabilities.get("account_id") if isinstance(capabilities, dict) else None
        if not isinstance(account_id, str) or not account_id:
            raise engine_invalid("no account identity")
        if client.account_id() != account_id:
            raise DomainError("fastmail_account_mismatch", "The engine reports a different Fastmail account than the one connected")
        if wanted is not None and client.engine_account(wanted) != account_id:
            raise DomainError("fastmail_account_mismatch", "account_id is not the connected Fastmail account")
        return capabilities

    def account_view(self, client, wanted, uow):
        """account(), memoized in a read unit only: approval (a write unit) asks the engine again."""
        memo = None if getattr(uow, "writable", True) else getattr(uow, "memo", None)
        key = ("fastmail_account", id(self), client.account_id() if wanted is None else wanted)
        if memo is None:
            return self.account(client, wanted)
        if key not in memo:
            memo[key] = self.account(client, wanted)
        return memo[key]

    def register(self, registry):
        for name, (arguments, text) in READS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="read", supports_signoff=False, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, external_read=True, default_mode="allow",
                description=instruction_text('operations-read-the-owner-s-fastmail-account-through-the') + text,
                read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow),
                read_outside=(lambda ctx, args, options, op=name: self.read_outside(op, ctx, args))
                             if name in OUTSIDE_READS else None))
        for name, (arguments, _, text) in MUTATIONS.items():
            sends = name in SENDING
            warning = (instruction_text('operations-sending-requires-owner-approval-of-the-exact-recipients') if sends
                       else instruction_text('operations-this-mutation-does-not-send-email'))
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="compound", supports_signoff=sends, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, default_mode="signoff" if sends else "allow",
                editable_fields=("subject", "body") if sends else (), revise=self.revise if sends else None, sends=sends,
                complete_references=complete_attachment_sources if name in COMPOSING else None,
                description=text + instruction_text('operations-queues-one-named-job-for-the-engine-read') + warning,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets))

    def read(self, op, ctx, args, uow):
        self.access(ctx, uow)
        client = self.client()
        if op == "fastmail_receipt_get":
            return self.checked(self.receipt(client, args["request_id"], uow))
        return self.checked(self.fetch(op, ctx, args, client))

    def read_outside(self, op, ctx, args):
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
        return self.checked(self.fetch(op, ctx, args, self.client()))

    def fetch(self, op, ctx, args, client):
        if op == "fastmail_capabilities_get":
            return self.account(client)
        account = self.account(client, args.get("account_id"))
        if op == "fastmail_identities_list":
            return client.identities()
        if op == "fastmail_folders_list":
            return client.folders()
        if op == "fastmail_messages_search":
            return client.search(args)
        if op == "fastmail_message_get":
            return self.opened(ctx, args, client.message(args["message_id"]), account["account_id"])
        if op == "fastmail_thread_get":
            page = client.thread(args["thread_id"], position=args.get("position"), limit=args.get("limit"))
            return readable(page, args.get("body_format", "text"))
        return self.attachment(client, args)

    @staticmethod
    def opened(ctx, args, result, account_id):
        agent = ctx.principal_kind == "agent"
        body_format = args.get("body_format") or ("short_links" if agent else "text")
        result = readable(result, body_format)
        message = result.get("message") if isinstance(result, dict) else None
        if not agent or not isinstance(message, dict):
            return result
        if body_format == "short_links":
            message = short_links(message)
        if isinstance(message.get("id"), str):
            message = {**message, "note_ref": mail_reference(account_id, message["id"])}
        return {**result, "message": message}

    @staticmethod
    def checked(result):
        if not isinstance(result, dict) or len(json.dumps(plain(result), default=str)) > MAX_RESULT_BYTES:
            raise engine_invalid("an invalid or oversized result")
        return plain(result)

    @staticmethod
    def job_state(uow, request_id):
        row = uow.connection.execute("SELECT state, attempts, error_json, definition_ref_json, created_at, updated_at FROM jobs "
                                     "WHERE id=? AND kind=?", (request_id, PROGRAM)).fetchone()
        if row is None:
            return None
        error, ref = (json.loads(value) if isinstance(value, (str, bytes)) else value
                      for value in (row["error_json"], row["definition_ref_json"]))
        return {"state": row["state"], "attempts": row["attempts"], "operation": (ref or {}).get("fastmail_operation"),
                "error_code": error.get("code") if isinstance(error, dict) else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def receipt(self, client, request_id, uow):
        job, receipt = self.job_state(uow, request_id), None
        try:
            self.account(client)
            receipt = client.receipt(request_id)
        except DomainError as exc:
            # An unreachable engine still leaves the job's own state to report.
            if job is None or exc.code != "operation_unavailable":
                raise
        if receipt is None and job is None:
            raise DomainError("not_found", "The engine has no receipt for this request id")
        operation = job and job["operation"]
        words = (mail_result(mail_job(uow, PROGRAM, request_id), operation, receipt, tool="fastmail")
                 if operation in COMPOSING else {})
        return {**words, "request_id": request_id, "receipt": receipt, "job": job}

    @staticmethod
    def attachment(client, args):
        chunk = client.attachment(args["attachment_id"], args["message_id"], offset=args.get("offset", 0),
                                  limit=args.get("limit", MAX_ATTACHMENT_CHUNK))
        if not isinstance(chunk, dict) or not isinstance(content := chunk.get("content"), bytes):
            raise engine_invalid("an invalid attachment chunk")
        headers = {str(key).lower(): value for key, value in (chunk.get("headers") or {}).items()}
        try:
            total, offset = int(headers["x-attachment-total"]), int(headers["x-attachment-offset"])
        except (KeyError, TypeError, ValueError):
            raise engine_invalid("incomplete attachment range metadata") from None
        end = offset + len(content)
        if total < 0 or offset < 0 or offset > total or end > total:
            raise engine_invalid("invalid attachment range metadata")
        return {"message_id": args["message_id"], "attachment_id": args["attachment_id"], "total": total, "offset": offset,
                "next_offset": end, "content_base64": base64.b64encode(content).decode()}

    def builder(self, op, ctx, args, options, uow, files=None):
        """files: the fixed copies of an earlier proposal; None copies them now."""
        self.access(ctx, uow)
        sends, composes = op in SENDING, op in COMPOSING
        if sends and ctx.principal_kind != "agent":
            raise _forbidden("Ask an authorized agent to propose the email, then approve its Signoff")
        if args.get("reply_message_id") and args.get("forward_message_id"):
            raise DomainError("validation_error", "A compose action cannot be both a reply and a forward")
        if sends and ("\x00" in args["body"] or not args["body"].strip() or not args["subject"].strip()
                      or any(char in args["subject"] for char in "\r\n\x00")):
            raise DomainError("validation_error", "Email requires a single-line subject and a nonempty body")
        client = self.client()
        capabilities = self.account_view(client, args["account_id"], uow)
        advertised = capabilities.get("actions")
        if not isinstance(advertised, list) or ACTIONS[op] not in advertised:
            raise DomainError("operation_unavailable", "This Fastmail account does not advertise the requested capability")
        if composes:
            check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        title = {"fastmail_send": "Send email", "fastmail_reply": "Reply by email",
                 "fastmail_forward": "Forward email"}.get(op) or op.replace("_", " ").title()
        source = forward_source(client, args["forward_message_id"]) if op == "fastmail_forward" else None
        if files is None:
            files = []
            if args.get("attachments"):
                self.outbox.prune(uow, PROGRAM)
                files = self.outbox.freeze(ctx, args["attachments"], uow)
        elif files:
            self.outbox.verify(files)
        if composes:
            check_size(files, [item.get("size") for item in (source or {}).get("attachments", ())], args["body"])
        builder = PlanBuilder(ctx, op, args, title, namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("fastmail_account", args["account_id"], op)
        builder.resources.append(label)
        hidden = {"attachments", "vacation", "masked_email"} | (set() if sends else {"body"})
        shown = {key: value for key, value in plain(args).items() if key not in hidden}
        if "attachments" in args:
            shown["attachments"] = files
        job = {"scope": "global", "account_id": args["account_id"], "operation": op, "arguments": plain(args)}
        warning = unconfirmed_send_fields(uow, PROGRAM, job, account=client.engine_account) if sends else ()
        builder.previews.append(StructuredPreview(label, (*warning, *(FieldChange(key, None, value)
                                                                      for key, value in shown.items()))))
        if source is not None:
            job["source_digest"] = canonical_hash(source)
            sender = (source.get("from") or {}).get("emailAddress", {}).get("address", "")
            names = ", ".join(item.get("name", "attachment") for item in source["attachments"]) or "None"
            builder.effects.extend([f"Source body:\nFrom: {sender}\nSubject: {source.get('subject') or ''}\n\n"
                                    + source["body"]["content"], "Source attachments: " + names])
        kept = len(builder.resources), len(builder.previews), len(builder.effects)
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"fastmail_operation": op, **({"mail_files": files} if files else {})})
        if sends:       # the job stays in the plan but is not a second preview of the email
            del builder.resources[kept[0]:], builder.previews[kept[1]:], builder.effects[kept[2]:]
        builder.effects.append(
            "Approving queues this email for sending. Saving edits does not send it." if sends else
            "The email engine receives one named, idempotent account action after current authorization is "
            "rechecked; an uncertain outcome is recovered from its receipt, never by sending again.")
        return builder

    def prepare(self, op, ctx, args, options, uow):
        builder = self.builder(op, ctx, args, options, uow)
        if op in SENDING:
            client = self.client()
            account = self.account_view(client, args["account_id"], uow)
            for fact in mail_facts(client, args, account, readable):
                builder.fact(*fact)
            for label, text, at in repeat_facts(uow, client, account, args, program=PROGRAM, operations=sorted(SENDING),
                                                replaces=getattr(options, "supersedes_signoff_id", None)):
                builder.fact(label, text, at, answer=True)
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self.access(ctx, uow)
        if (op := plan.operation_name) not in SENDING:
            return
        args = plain(plan.arguments)
        refuse_inline(args)
        self.runtime.registry.bind_arguments(op, args)
        capabilities = self.account_view(self.client(), args["account_id"], uow)
        check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        jobs = [change for change in plan.changes if change.resource.resource_type == "jobs"]
        expected = {"scope": "global", "account_id": args["account_id"], "operation": op, "arguments": args}
        if op == "fastmail_forward":
            expected["source_digest"] = canonical_hash(forward_source(self.client(), args["forward_message_id"]))
        if len(jobs) != 1 or plain(jobs[0].values.get("arguments_json")) != expected:
            raise DomainError("invalid_plan", "Email job differs from the reviewed content")
        if args.get("attachments"):
            self.outbox.verify(job_files(plain(jobs[0].values), args))

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        args = {**plain(original.arguments), **changes}
        self.runtime.registry.bind_arguments(original.operation_name, args)
        files = job_files(plain(_job_change(original).values), args)
        return self.builder(original.operation_name, ctx, args, None, uow, files=files).build()

    @staticmethod
    def apply(ctx, plan, uow):
        apply_records(ctx, plan, uow)
        job_id = _job_change(plan).resource.resource_id
        return {"job_id": job_id, **({"state": "queued"} if plan.operation_name in COMPOSING else {})}
