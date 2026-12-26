"""The ``fastmail_*`` account operations: policy, validation and the durable job boundary around the engine's account API.

Account mail has no Project. Every operation is Global, requires the ``manage_fastmail`` capability, and names the Fastmail
account it means; sending and drafting name a real provider identity (``identity_id`` and the matching ``from_address``), which
is checked against the account's own identity list before a job exists and again by the engine before anything is sent. An
alias is simply an identity of the account: what an alias is for lives in the owner's Email Management instructions.

Sending, replying and forwarding require exact owner Signoff. Subject and body can be revised through the shared message
editor; recipients, sender and attachments stay frozen. Other account mutations retain their existing policy. The caller's
tool grants, Global capability and account authority still decide who may call them. A mutation queues one named background job; the job id is the request id of
the engine's idempotent ledger, so the outcome is read with ``fastmail_receipt_get`` (``jobs_get`` needs a routine grant)."""

from __future__ import annotations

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

from .readable import FORMATS, readable, short_links

CAPABILITY = "manage_fastmail"
PROGRAM = "fastmail.account_mutation"
MAX_RESULT_BYTES = 12 * 1024 * 1024
MAX_ATTACHMENT_CHUNK = 5 * 1024 * 1024

_ACCOUNT = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": r"^[A-Za-z0-9_-]+$",
            "description": instruction_text('operations-the-fastmail-account-id-reported-by-fastmail-capabilities')}
_REF = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": r"^[A-Za-z0-9_.:@/-]+$"}
_KEYWORDS = {"type": "array", "maxItems": 20, "uniqueItems": True,
             "items": {"type": "string", "minLength": 1, "maxLength": 64, "pattern": r"^\$?[A-Za-z0-9_-]+$"}}
_ADDRESS = {"type": "string", "minLength": 3, "maxLength": 254, "pattern": r"^[A-Za-z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Za-z0-9.-]+$"}
_EXPECTED = {"expected_state": {"type": "string", "minLength": 1, "maxLength": 200}}
_COMPOSE_FIELDS = {
    "account_id": _ACCOUNT,
    "identity_id": {**_REF, "description": instruction_text('operations-an-identity-id-from-fastmail-identities-list-its')},
    "from_address": _ADDRESS,
    "to": {"type": "array", "minItems": 1, "maxItems": 50, "items": _ADDRESS},
    "cc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "bcc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "subject": {"type": "string", "minLength": 1, "maxLength": 998},
    "body": {"type": "string", "minLength": 1, "maxLength": 50_000},
    "attachments": attachments_schema("At most 20 MiB together, forwarded files included.")}
_COMPOSE_REQUIRED = ("account_id", "identity_id", "from_address", "to", "subject", "body")
_VACATION = schema({"id": _REF, "isEnabled": {"type": "boolean"}, "fromDate": TEXT, "toDate": TEXT,
                    "subject": {"type": "string", "maxLength": 998}, "textBody": {"type": "string", "maxLength": 50_000}})
_MASKED_EMAIL = schema({"id": _REF, "state": {"type": "string", "enum": ["enabled", "disabled"]},
                        "description": {"type": "string", "maxLength": 255},
                        "forDomain": {"type": "string", "maxLength": 255, "pattern": r"^[A-Za-z0-9.-]+$"},
                        "url": {"type": "string", "maxLength": 2000},
                        "emailPrefix": {"type": "string", "maxLength": 64, "pattern": r"^[A-Za-z0-9._+-]+$"}})

# An agent reads the words of a message, list mail's long addresses cut short; ``text`` returns every address in full and
# ``source`` the body exactly as the provider holds it. A person's read is ``text`` unless it asks otherwise.
_BODY_FORMAT = {"type": "string", "enum": list(FORMATS), "default": "short_links"}

READS = {
    "fastmail_capabilities_get": (schema(), instruction_text('operations-the-configured-fastmail-account-its-id-supported-actions')),
    "fastmail_identities_list": (schema(), instruction_text('operations-the-account-s-sending-identities-id-name-email')),
    "fastmail_folders_list": (schema(), instruction_text('operations-the-account-s-folders-with-their-ids-and')),
    "fastmail_messages_search": (schema({
        "q": TEXT, "from": _ADDRESS, "to": _ADDRESS, "subject": TEXT, "in_mailbox": _REF,
        "has_keyword": {"type": "string", "minLength": 1, "maxLength": 64}, "before": TEXT, "after": TEXT,
        "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "position": {"type": "integer", "minimum": 0}}),
        instruction_text('operations-search-messages-in-the-account-at-most-100')),
    "fastmail_message_get": (schema({"account_id": _ACCOUNT, "message_id": _REF, "body_format": _BODY_FORMAT}, ("message_id",)),
                             instruction_text('operations-read-one-message-with-its-expected-state-optional')),
    "fastmail_thread_get": (schema({"account_id": _ACCOUNT, "thread_id": _REF, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                                    "position": {"type": "integer", "minimum": 0}, "body_format": _BODY_FORMAT}, ("thread_id",)),
                            instruction_text('operations-read-one-thread-page-at-most-100-messages')),
    "fastmail_attachment_get": (schema({"attachment_id": _REF, "message_id": _REF, "offset": {"type": "integer", "minimum": 0},
                                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ATTACHMENT_CHUNK}},
                                       ("attachment_id", "message_id")),
                                instruction_text('operations-read-one-attachment-range-at-most-5-mib')),
    "fastmail_receipt_get": (schema({"request_id": _REF}, ("request_id",)),
                             instruction_text('operations-look-up-a-mutation-by-its-request-id')
                             + " For a mail, `mail` says: draft saved, queued, sent (sent_id), failed, cancelled or not known."),
}
MUTATIONS = {
    "fastmail_message_update": (schema({
        "account_id": _ACCOUNT, "message_id": _REF, "add_keywords": _KEYWORDS, "remove_keywords": _KEYWORDS,
        "move_to_folder_id": _REF, "trash": {"type": "boolean"}, "restore": {"type": "boolean"}, "seen": {"type": "boolean"},
        "flagged": {"type": "boolean"}, "answered": {"type": "boolean"}, **_EXPECTED},
        ("account_id", "message_id", "expected_state")), "message_update",
        instruction_text('operations-mark-move-trash-or-restore-one-message-ordinary')),
    "fastmail_message_delete": (schema({"account_id": _ACCOUNT, "message_id": _REF, **_EXPECTED},
                                       ("account_id", "message_id", "expected_state")), "message_delete",
                                instruction_text('operations-delete-one-message-the-delete-itself-is-a')),
    "fastmail_folder_create": (schema({"account_id": _ACCOUNT, "name": {"type": "string", "minLength": 1, "maxLength": 100}},
                                      ("account_id", "name")), "folder_create", instruction_text('operations-create-a-folder')),
    "fastmail_folder_update": (schema({"account_id": _ACCOUNT, "folder_id": _REF, "name": {"type": "string", "minLength": 1,
                                       "maxLength": 100}, **_EXPECTED}, ("account_id", "folder_id", "name", "expected_state")),
                               "folder_update", instruction_text('operations-rename-a-folder')),
    "fastmail_folder_delete": (schema({"account_id": _ACCOUNT, "folder_id": _REF, **_EXPECTED},
                                      ("account_id", "folder_id", "expected_state")), "folder_delete", instruction_text('operations-delete-a-folder')),
    "fastmail_draft_create": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF, "forward_message_id": _REF}, _COMPOSE_REQUIRED),
                              "create_draft", instruction_text('operations-save-a-draft-from-a-real-account-identity')),
    "fastmail_draft_update": (schema({**_COMPOSE_FIELDS, "message_id": _REF, "reply_message_id": _REF, "forward_message_id": _REF,
                                      **_EXPECTED}, (*_COMPOSE_REQUIRED, "message_id", "expected_state")),
                              "update_draft", instruction_text('operations-replace-one-draft-s-content-nothing-is-sent')),
    "fastmail_send": (schema(_COMPOSE_FIELDS, _COMPOSE_REQUIRED), "send",
                      instruction_text('operations-send-a-new-message-from-a-real-account')),
    "fastmail_reply": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF}, (*_COMPOSE_REQUIRED, "reply_message_id")), "send",
                       instruction_text('operations-send-a-reply-to-one-message-from-a')),
    "fastmail_forward": (schema({**_COMPOSE_FIELDS, "forward_message_id": _REF}, (*_COMPOSE_REQUIRED, "forward_message_id")), "send",
                         instruction_text('operations-forward-one-message-with-its-original-body-and')),
    "fastmail_vacation_set": (schema({"account_id": _ACCOUNT, "vacation": _VACATION}, ("account_id", "vacation")), "vacation_set",
                              instruction_text('operations-set-the-account-s-vacation-responder-if-the')),
    "fastmail_masked_email_set": (schema({"account_id": _ACCOUNT, "masked_email": _MASKED_EMAIL}, ("account_id", "masked_email")),
                                  "masked_email_set", instruction_text('operations-create-or-update-a-masked-email-if-the')),
}
SENDING = frozenset({"fastmail_send", "fastmail_reply", "fastmail_forward"})
COMPOSING = frozenset({"fastmail_draft_create", "fastmail_draft_update", "fastmail_send", "fastmail_reply", "fastmail_forward"})
ACTIONS = {name: entry[1] for name, entry in MUTATIONS.items()}      # operation -> engine action
EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
# Reads whose engine call needs no store: only the account check does, and it runs in a unit of its own before the call. The
# other reads keep the in-unit handler: ``fastmail_receipt_get`` also reads the job row it reports, and the three remaining
# provider reads are not on the slow-unit evidence list this change comes from.
OUTSIDE_READS = frozenset({"fastmail_capabilities_get", "fastmail_identities_list", "fastmail_messages_search",
                           "fastmail_message_get"})


def catalog_entries() -> tuple[CatalogEntry, ...]:
    """Operation metadata, declared before the registry opens (the descriptors themselves are built at install)."""
    return (*(CatalogEntry(name, False, "read", EXPOSURE, False) for name in READS),
            *(CatalogEntry(name, name in SENDING, "compound", EXPOSURE, False, proof=name in SENDING)
              for name in MUTATIONS))


def mail_reference(account_id: str, message_id: str) -> dict:
    """The ``note_refs`` entry that cites one message, both parts percent-escaped like JavaScript ``encodeURIComponent``."""
    parts = (quote(part, safe="!*'()") for part in (account_id, message_id))
    return {"type": "email", "id": ":".join(("fastmail", *parts))}


def native_payload(payload: dict, attachments=()) -> dict:
    """The typed engine action fields. The tool names each attached file by its source; ``attachments`` are those files'
    fixed copies as the engine takes them."""
    result = dict(payload)
    result.pop("account_id", None)
    if result.get("attachments"):
        result["attachments"] = list(attachments)
    return result


def forward_source(client, message_id):
    """Capture only immutable provider message content; folder/read flags do not affect approval."""
    response = client.message(message_id)
    message = response.get('message') if isinstance(response, dict) else None
    if (not isinstance(message, dict) or not isinstance(message.get('body'), dict)
            or not isinstance(message.get('from'), dict) or not isinstance(message['from'].get('emailAddress'), dict)
            or not isinstance(message.get('subject'), str) or message.get('id') != message_id or message.get('bodyTruncated') is not False
            or not isinstance(message.get('body', {}).get('content'), str)
            or not isinstance(message.get('attachments'), list)
            or any(not isinstance(item, dict) or not isinstance(item.get('name'), str) for item in message['attachments'])):
        raise DomainError('invalid_plan', 'The complete forwarded message is unavailable')
    return {key: message.get(key) for key in ('id', 'from', 'subject', 'body', 'attachments')}


def account_authority(ctx, uow, resolver):
    """The one account gate: the installation owner, the configured ecosystem Ordubashy or an explicitly granted global worker."""
    from qorqut.agents.session_access import is_session
    if ctx.project_id is not None or CAPABILITY not in ctx.global_capabilities:
        raise DomainError("forbidden", "Fastmail requires the explicit Global account grant")
    installation = uow.repository("installation").get("service")
    if ctx.principal_kind == "human":
        if not installation or installation["owner_principal_id"] != ctx.principal_id:
            raise DomainError("forbidden", "The Fastmail account belongs to the installation owner")
        return
    if ctx.principal_kind != "agent":
        raise DomainError("forbidden", "The Fastmail account is available only to the owner or an authorized global agent")
    if not installation:
        raise DomainError("forbidden", "Installation identity is unavailable")
    # A global capability is necessary but deliberately insufficient on its own: a generic ecosystem profile must not become a
    # private-mail proxy. Resolve from the authoritative profile, never from a caller field.
    profile, _ = resolver.profile(ctx.principal, connection=uow.connection)
    from qorqut.management import ManagementService
    coordinator = profile.data["role"]["id"] == "ordubashy" and ManagementService._coordinator(uow) == ctx.principal_id
    if (profile.data["status"] != "active" or profile.scope.kind != "ecosystem"
            or not (coordinator or is_session(uow.connection, ctx.principal_id))):
        raise DomainError("forbidden", "Fastmail requires the configured ecosystem Ordubashy or a session started with it")


def check_sender(identities, identity_id: str, from_address: str) -> dict:
    """The account identity that may send as ``from_address``; a mismatch, an unknown identity or one the engine would refuse
    (an automatic Bcc or Reply-To override) is denied before anything is queued."""
    identity = next((item for item in identities if isinstance(item, dict) and item.get("id") == identity_id), None)
    if identity is None:
        raise DomainError("fastmail_sender_identity_denied", "identity_id is not an identity of this Fastmail account")
    if str(identity.get("email", "")).lower() != from_address.lower():
        raise DomainError("fastmail_sender_identity_mismatch", "from_address does not match the email of the chosen identity")
    if identity.get("bcc") or identity.get("replyTo"):
        raise DomainError("fastmail_sender_identity_denied", "This identity has an automatic Bcc or Reply-To and cannot be used")
    return identity


class FastmailOperations:
    """Registers the descriptors on the open registry and serves their handlers through the lazily built engine client."""

    def __init__(self, runtime, provider):
        self.runtime, self.provider = runtime, provider
        self.programs = runtime.programs

    @cached_property
    def outbox(self):
        return Outbox.of(self.runtime, "fastmail")

    # -- access ----------------------------------------------------------------------------------------------------
    def access(self, ctx, uow):
        account_authority(ctx, uow, self.runtime.resolver)

    def client(self):
        return self.provider.client()

    def account(self, client, wanted=None) -> dict:
        """The engine's capability view, checked to be the connected account and, when named, the account the caller meant.
        The engine names the account by its own id (``store.registry_id``); a plan or job made while Fastmail still named it by
        its JMAP id means the same account."""
        capabilities = client.capabilities()
        account_id = capabilities.get("account_id") if isinstance(capabilities, dict) else None
        if not isinstance(account_id, str) or not account_id:
            raise DomainError("external_result_invalid", "The Fastmail engine returned no account identity")
        if client.account_id() != account_id:
            raise DomainError("fastmail_account_mismatch", "The engine reports a different Fastmail account than the one connected")
        if wanted is not None and client.engine_account(wanted) != account_id:
            raise DomainError("fastmail_account_mismatch", "account_id is not the connected Fastmail account")
        return capabilities

    def account_view(self, client, wanted, uow):
        """The account's capability view, asked once per read unit: ``prepare`` and ``validate_targets`` of one proposal both
        ask it while the engine's read unit is open, so the second uses the first's answer. The unit's memo ends with the
        unit, and a write unit (the owner's approval) never reads it, so approval asks the engine again."""
        memo = getattr(uow, "memo", None) if not getattr(uow, "writable", True) else None
        key = ("fastmail_account", id(self), wanted if wanted is not None else client.account_id())
        if memo is not None and key in memo:
            return memo[key]
        capabilities = self.account(client, wanted)
        if memo is not None:
            memo[key] = capabilities
        return capabilities

    # -- registration ----------------------------------------------------------------------------------------------
    def register(self, registry) -> None:
        for name, (arguments, text) in READS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="read", supports_signoff=False, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, external_read=True, default_mode="allow",
                description=instruction_text('operations-read-the-owner-s-fastmail-account-through-the') + text,
                read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow),
                read_outside=(lambda ctx, args, options, op=name: self.read_outside(op, ctx, args))
                             if name in OUTSIDE_READS else None))
        for name, (arguments, _, text) in MUTATIONS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="compound", supports_signoff=name in SENDING, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, default_mode="signoff" if name in SENDING else "allow",
                editable_fields=("subject", "body") if name in SENDING else (),
                revise=self.revise if name in SENDING else None, sends=name in SENDING,
                complete_references=complete_attachment_sources if name in COMPOSING else None,
                description=text + instruction_text('operations-queues-one-named-job-for-the-engine-read')
                            + (instruction_text('operations-sending-requires-owner-approval-of-the-exact-recipients')
                             if name in SENDING else instruction_text('operations-this-mutation-does-not-send-email')),
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets))

    # -- reads -----------------------------------------------------------------------------------------------------
    def read(self, op, ctx, args, uow):
        self.access(ctx, uow)
        client = self.client()
        if op == "fastmail_receipt_get":
            return self.checked(self.receipt(client, args["request_id"], uow))
        return self.checked(self.fetch(op, ctx, args, client))

    def read_outside(self, op, ctx, args):
        """The same answer as ``read`` for a read whose engine call needs no store: the account check runs in its own short
        unit, which is closed before the engine is asked, so a slow engine holds no pooled connection and no read snapshot.
        The result, every error and every check are exactly the in-unit handler's; only the unit's lifetime differs."""
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
        return self.checked(self.fetch(op, ctx, args, self.client()))

    def fetch(self, op, ctx, args, client):
        """The engine call behind one read: no database work, so it runs in the caller's unit (``read``) or after it
        (``read_outside``)."""
        if op == "fastmail_capabilities_get":
            return self.account(client)
        account = self.account(client, args.get("account_id"))  # prove the configured and any explicitly named account first
        if op == "fastmail_identities_list":
            return client.identities()
        if op == "fastmail_folders_list":
            return client.folders()
        if op == "fastmail_messages_search":
            return client.search(args)
        if op == "fastmail_message_get":
            return self.opened(ctx, args, client.message(args["message_id"]), account["account_id"])
        if op == "fastmail_thread_get":     # a page of message ids; each is opened with fastmail_message_get
            return readable(client.thread(args["thread_id"], position=args.get("position"), limit=args.get("limit")),
                            args.get("body_format", "text"))
        return self.attachment(client, args)

    @staticmethod
    def opened(ctx, args, result, account_id):
        """One opened message. An agent gets its reference, and list mail's long addresses cut short unless it asked for
        ``text`` or ``source``; the owner's own view is the text as before."""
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
            raise DomainError("external_result_invalid", "The Fastmail engine returned an invalid or oversized result")
        return plain(result)

    @staticmethod
    def job_state(uow, request_id):
        """The state of one of this extension's mutation jobs, without its arguments, or None for any other id."""
        row = uow.connection.execute("SELECT state, attempts, error_json, definition_ref_json, created_at, updated_at FROM jobs "
                                     "WHERE id=? AND kind=?", (request_id, PROGRAM)).fetchone()
        if row is None:
            return None
        error, ref = row["error_json"], row["definition_ref_json"]
        error = json.loads(error) if isinstance(error, (str, bytes)) else error
        ref = json.loads(ref) if isinstance(ref, (str, bytes)) else ref
        return {"state": row["state"], "attempts": row["attempts"], "operation": (ref or {}).get("fastmail_operation"),
                "error_code": error.get("code") if isinstance(error, dict) else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def receipt(self, client, request_id, uow):
        job = self.job_state(uow, request_id)
        try:
            self.account(client)
            receipt = client.receipt(request_id)
        except DomainError as exc:
            if job is None or exc.code != "operation_unavailable":
                raise
            receipt = None          # the engine cannot be asked now; the job's own state is still worth reporting
        if receipt is None and job is None:
            raise DomainError("not_found", "The engine has no receipt for this request id")
        operation = (job or {}).get("operation")
        words = mail_result(mail_job(uow, PROGRAM, request_id), operation, receipt, tool="fastmail") if operation in COMPOSING else {}
        return {**words, "request_id": request_id, "receipt": receipt, "job": job}

    @staticmethod
    def attachment(client, args):
        chunk = client.attachment(args["attachment_id"], args["message_id"], offset=args.get("offset", 0),
                                  limit=args.get("limit", MAX_ATTACHMENT_CHUNK))
        if not isinstance(chunk, dict) or not isinstance(chunk.get("content"), bytes):
            raise DomainError("external_result_invalid", "The Fastmail engine returned an invalid attachment chunk")
        headers = {str(key).lower(): value for key, value in (chunk.get("headers") or {}).items()}
        try:
            total, offset = int(headers["x-attachment-total"]), int(headers["x-attachment-offset"])
        except (KeyError, TypeError, ValueError):
            raise DomainError("external_result_invalid", "The Fastmail engine returned incomplete attachment range metadata") from None
        if total < 0 or offset < 0 or offset > total or offset + len(chunk["content"]) > total:
            raise DomainError("external_result_invalid", "The Fastmail engine returned invalid attachment range metadata")
        return {"message_id": args["message_id"], "attachment_id": args["attachment_id"], "total": total, "offset": offset,
                "next_offset": offset + len(chunk["content"]), "content_base64": base64.b64encode(chunk["content"]).decode()}

    # -- mutations -------------------------------------------------------------------------------------------------
    def builder(self, op, ctx, args, options, uow, files=None):
        """``files`` are the fixed copies an earlier proposal of this mail made; without them the files are copied now."""
        self.access(ctx, uow)
        if op in SENDING and ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Ask an authorized agent to propose the email, then approve its Signoff")
        if args.get("reply_message_id") and args.get("forward_message_id"):
            raise DomainError("validation_error", "A compose action cannot be both a reply and a forward")
        if op in SENDING and ('\x00' in args['body'] or not args['body'].strip()
                or not args['subject'].strip() or any(c in args['subject'] for c in '\r\n\x00')):
            raise DomainError('validation_error', 'Email requires a single-line subject and a nonempty body')
        client = self.client()
        capabilities = self.account_view(client, args["account_id"], uow)
        advertised = capabilities.get("actions")
        action = ACTIONS[op]
        if not isinstance(advertised, list) or action not in advertised:
            raise DomainError("operation_unavailable", "This Fastmail account does not advertise the requested capability")
        if op in COMPOSING:
            check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        title = {'fastmail_send': 'Send email', 'fastmail_reply': 'Reply by email', 'fastmail_forward': 'Forward email'}.get(op, op.replace('_', ' ').title())
        source = forward_source(client, args['forward_message_id']) if op == 'fastmail_forward' else None
        if files is None:
            files = []
            if args.get("attachments"):
                self.outbox.prune(uow, PROGRAM)
                files = self.outbox.freeze(ctx, args["attachments"], uow)
        elif files:
            self.outbox.verify(files)
        if op in COMPOSING:
            check_size(files, [item.get("size") for item in (source or {}).get("attachments", ())], args["body"])
        builder = PlanBuilder(ctx, op, args, title, namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("fastmail_account", args["account_id"], op)
        builder.resources.append(label)
        shown = {key: value for key, value in plain(args).items() if key not in {"attachments", "vacation", "masked_email"} and (op in SENDING or key != "body")}
        if "attachments" in args:
            shown["attachments"] = files
        job = {"scope": "global", "account_id": args["account_id"], "operation": op, "arguments": plain(args)}
        warning = unconfirmed_send_fields(uow, PROGRAM, job, account=client.engine_account) if op in SENDING else ()
        builder.previews.append(StructuredPreview(label, (*warning, *(FieldChange(key, None, value) for key, value in shown.items()))))
        if source is not None:
            job['source_digest'] = canonical_hash(source)
            sender = (source.get('from') or {}).get('emailAddress', {}).get('address', '')
            builder.effects.extend([
                'Source body:\n' + f"From: {sender}\nSubject: {source.get('subject') or ''}\n\n" + source['body']['content'],
                'Source attachments: ' + (', '.join(item.get('name', 'attachment') for item in source['attachments']) or 'None')])
        shown_lengths = (len(builder.resources), len(builder.previews), len(builder.effects))
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"fastmail_operation": op, **({"mail_files": files} if files else {})})
        if op in SENDING:
            # Keep the queued job in the frozen plan, without exposing its machinery as a second email preview.
            del builder.resources[shown_lengths[0]:], builder.previews[shown_lengths[1]:], builder.effects[shown_lengths[2]:]
        builder.effects.append("Approving queues this email for sending. Saving edits does not send it." if op in SENDING else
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
        if plan.operation_name in SENDING:
            args = plain(plan.arguments)
            refuse_inline(args)
            self.runtime.registry.bind_arguments(plan.operation_name, args)
            capabilities = self.account_view(self.client(), args['account_id'], uow)
            check_sender(capabilities.get('identities') or [], args['identity_id'], args['from_address'])
            jobs = [c for c in plan.changes if c.resource.resource_type == 'jobs']
            expected = {'scope': 'global', 'account_id': args['account_id'], 'operation': plan.operation_name, 'arguments': args}
            if plan.operation_name == 'fastmail_forward':
                expected['source_digest'] = canonical_hash(forward_source(self.client(), args['forward_message_id']))
            if len(jobs) != 1 or plain(jobs[0].values.get('arguments_json')) != expected:
                raise DomainError('invalid_plan', 'Email job differs from the reviewed content')
            if args.get('attachments'):
                self.outbox.verify(job_files(plain(jobs[0].values), args))

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        args = {**plain(original.arguments), **changes}
        self.runtime.registry.bind_arguments(original.operation_name, args)
        job = next(change for change in original.changes if change.resource.resource_type == "jobs")
        files = job_files(plain(job.values), args)
        return self.builder(original.operation_name, ctx, args, None, uow, files=files).build()

    @staticmethod
    def apply(ctx, plan, uow):
        apply_records(ctx, plan, uow)
        job_id = next(change.resource.resource_id for change in plan.changes if change.resource.resource_type == "jobs")
        # A draft is not saved yet when this answers: fastmail_receipt_get says when it is.
        return {"job_id": job_id, **({"state": "queued"} if plan.operation_name in COMPOSING else {})}
