"""The ``gmail_*`` account operations: policy, validation and the durable job boundary around the engine's account API.

A copy, for Gmail, of the Fastmail extension's ``fastmail_*`` operations (that extension is an optional add-on this package
must not import). Account mail has no Project. Every operation is Global, requires the ``manage_gmail`` capability and acts on
the ONE connected Gmail account; sending and drafting name a real sending identity (``identity_id`` and the matching
``from_address``), checked against the account's own identity list before a job exists and again by the engine before anything
is sent.

Sending, replying and forwarding always require the owner's exact Signoff; only ``subject`` and ``body`` can be revised in the
shared message editor, recipients, sender and attachments stay frozen. Tidy changes (read, star, labels, archive, move, bin,
restore, drafts, labels as folders) need no Signoff. No tool deletes mail for good. A mutation queues one named background
job; the job id is the request id of the engine's idempotent ledger, so the outcome is read with ``gmail_receipt_get``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import TEXT, PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, canonical_hash, plain

from .client import MAX_ATTACHMENT_CHUNK, GmailClient
from .readable import FORMATS, readable

CAPABILITY = "manage_gmail"
PROGRAM = "gmail.account_mutation"
QUEUE = "google"
MAX_INLINE_ATTACHMENT_BASE64 = 1 * 1024 * 1024          # below the 2 MiB MCP request ceiling; no separate upload protocol
MAX_RESULT_BYTES = 12 * 1024 * 1024
# One fixed refusal while the background worker of the send program is missing (set-up registers it); it names no caller data.
NO_WORKER = ("Gmail sending is not ready on this host. When the owner asks for it, run google_setup (action status) "
             "and follow what it returns.")

_ACCOUNT = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": r"^[A-Za-z0-9_-]+$"}
_REF = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": r"^[A-Za-z0-9_.:@/-]+$"}
_KEYWORDS = {"type": "array", "maxItems": 20, "uniqueItems": True,
             "items": {"type": "string", "minLength": 1, "maxLength": 64, "pattern": r"^\$?[A-Za-z0-9_-]+$"}}
# Address, file name and media type patterns are checked in code (``check_addresses``, ``check_attachments``) with fixed
# messages, not in the schemas: a schema is loaded into every agent start, and these would repeat in five compose tools.
_ADDRESS = {"type": "string", "minLength": 3, "maxLength": 254}
_ADDRESS_PATTERN = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Za-z0-9.-]+$")
_FILENAME_PATTERN = re.compile(r"^[^/\\\x00\r\n]+$")
_MEDIA_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9!#$&^_.+\-]+/[A-Za-z0-9!#$&^_.+\-]+$")
_EXPECTED = {"expected_state": {"type": "string", "minLength": 1, "maxLength": 200}}
_ATTACHMENT = schema({
    "filename": {"type": "string", "minLength": 1, "maxLength": 255},
    "content_base64": {"type": "string", "maxLength": MAX_INLINE_ATTACHMENT_BASE64},
    "content_type": {"type": "string", "minLength": 3, "maxLength": 150},
    "sha256": {"type": "string", "description": "Hex SHA-256 of the decoded bytes."}},
    ("filename", "content_base64", "content_type", "sha256"))
# ``account_id`` is optional everywhere: there is one connected account, and the host fills it in.
_COMPOSE_FIELDS = {
    "account_id": _ACCOUNT,
    "identity_id": {**_REF, "description": "From gmail_identities_list."},
    "from_address": _ADDRESS,
    "to": {"type": "array", "minItems": 1, "maxItems": 50, "items": _ADDRESS},
    "cc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "bcc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "subject": {"type": "string", "minLength": 1, "maxLength": 998},
    "body": {"type": "string", "minLength": 1, "maxLength": 50_000},
    "attachments": {"type": "array", "maxItems": 10, "items": _ATTACHMENT,
                    "description": "Inline data, 1 MiB of base64 in all."}}
_COMPOSE_REQUIRED = ("identity_id", "from_address", "to", "subject", "body")

# An agent reads the words of a message; ``source`` returns the body exactly as the provider holds it.
_BODY_FORMAT = {"type": "string", "enum": list(FORMATS), "default": "text"}

# Tool descriptions are loaded into every start of an agent that has these tools: short and factual.
READS = {
    "gmail_capabilities_get": (schema(), "The connected Gmail account: supported actions, labels (folders) with their state, "
                                         "sending identities."),
    "gmail_identities_list": (schema(), "The sending identities (id, name, email). Compose tools need identity_id and its "
                                        "from_address."),
    "gmail_folders_list": (schema(), "Labels and the ARCHIVE folder with their ids, and the state that folder changes need "
                                     "as expected_state."),
    "gmail_messages_search": (schema({
        "q": TEXT, "from": _ADDRESS, "to": _ADDRESS, "subject": TEXT, "in_mailbox": _REF,
        "has_keyword": {"type": "string", "minLength": 1, "maxLength": 64}, "before": TEXT, "after": TEXT,
        "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "position": {"type": "integer", "minimum": 0}}),
        "Search messages. Ids only, newest first, at most 100 per page. in_mailbox and has_keyword take label ids."),
    "gmail_message_get": (schema({"account_id": _ACCOUNT, "message_id": _REF, "body_format": _BODY_FORMAT}, ("message_id",)),
                          "Read one message and its expected_state (needed for changes). HTML becomes text; body_format "
                          "source keeps the original."),
    "gmail_thread_get": (schema({"account_id": _ACCOUNT, "thread_id": _REF, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                                 "position": {"type": "integer", "minimum": 0}, "body_format": _BODY_FORMAT}, ("thread_id",)),
                         "Read one thread's message ids, at most 100 per page."),
    "gmail_attachment_get": (schema({"attachment_id": _REF, "message_id": _REF, "offset": {"type": "integer", "minimum": 0},
                                     "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ATTACHMENT_CHUNK}},
                                    ("attachment_id", "message_id")),
                             "Read one attachment range as base64, at most 5 MiB; continue at next_offset."),
    "gmail_receipt_get": (schema({"request_id": _REF}, ("request_id",)), "The outcome of a change by its job_id."),
}
# operation -> (arguments, engine action, description)
MUTATIONS = {
    "gmail_message_update": (schema({
        "account_id": _ACCOUNT, "message_id": _REF, "add_keywords": _KEYWORDS, "remove_keywords": _KEYWORDS,
        "move_to_folder_id": _REF, "trash": {"type": "boolean"}, "restore": {"type": "boolean"}, "seen": {"type": "boolean"},
        "flagged": {"type": "boolean"}, **_EXPECTED}, ("message_id", "expected_state")), "message_update",
        "Mark read (seen), star (flagged), add or remove labels (add_keywords, remove_keywords: label ids), move to a label or "
        "ARCHIVE (move_to_folder_id), bin (trash) or restore. Needs expected_state. Never deletes for good. Returns job_id."),
    "gmail_folder_create": (schema({"account_id": _ACCOUNT, "name": {"type": "string", "minLength": 1, "maxLength": 100}},
                                   ("name",)), "folder_create", "Create a label. Returns job_id."),
    "gmail_folder_update": (schema({"account_id": _ACCOUNT, "folder_id": _REF, "name": {"type": "string", "minLength": 1,
                                    "maxLength": 100}, **_EXPECTED}, ("folder_id", "name", "expected_state")),
                            "folder_update", "Rename a label (needs expected_state). Returns job_id."),
    "gmail_folder_delete": (schema({"account_id": _ACCOUNT, "folder_id": _REF, **_EXPECTED},
                                   ("folder_id", "expected_state")), "folder_delete",
                            "Delete a label; its messages stay (needs expected_state). Returns job_id."),
    "gmail_draft_create": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF, "forward_message_id": _REF}, _COMPOSE_REQUIRED),
                           "create_draft", "Save a draft from a sending identity. Sends nothing. Returns job_id."),
    "gmail_draft_update": (schema({**_COMPOSE_FIELDS, "message_id": _REF, "reply_message_id": _REF, "forward_message_id": _REF,
                                   **_EXPECTED}, (*_COMPOSE_REQUIRED, "message_id", "expected_state")),
                           "update_draft", "Replace one draft's content (message_id: the draft; needs expected_state). "
                                           "Sends nothing. Returns job_id."),
    "gmail_send": (schema(_COMPOSE_FIELDS, _COMPOSE_REQUIRED), "send",
                   "Send a new message. The owner must approve the exact recipients, subject and body first (Signoff)."),
    "gmail_reply": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF}, (*_COMPOSE_REQUIRED, "reply_message_id")), "send",
                    "Send a reply to reply_message_id; same owner approval."),
    "gmail_forward": (schema({**_COMPOSE_FIELDS, "forward_message_id": _REF}, (*_COMPOSE_REQUIRED, "forward_message_id")), "send",
                      "Forward forward_message_id with its original body and attachments; same owner approval."),
}
SENDING = frozenset({"gmail_send", "gmail_reply", "gmail_forward"})
COMPOSING = frozenset({"gmail_draft_create", "gmail_draft_update", *SENDING})
ACTIONS = {name: entry[1] for name, entry in MUTATIONS.items()}      # operation -> engine action
EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
TITLES = {"gmail_send": "Send Gmail message", "gmail_reply": "Reply by Gmail", "gmail_forward": "Forward Gmail message",
          "gmail_draft_create": "Save Gmail draft", "gmail_draft_update": "Update Gmail draft",
          "gmail_message_update": "Change Gmail message", "gmail_folder_create": "Create Gmail label",
          "gmail_folder_update": "Rename Gmail label", "gmail_folder_delete": "Delete Gmail label"}
OPERATIONS = (*READS, *MUTATIONS)


def catalog_entries() -> tuple[CatalogEntry, ...]:
    """Operation metadata, declared before the registry opens (the descriptors themselves are built at install)."""
    return (*(CatalogEntry(name, False, "read", EXPOSURE, False) for name in READS),
            *(CatalogEntry(name, name in SENDING, "compound", EXPOSURE, False) for name in MUTATIONS))


def native_payload(operation: str, payload: dict) -> dict:
    """The typed engine action fields: the tool names inline attachment data ``content_base64``, the engine ``data_base64``."""
    result = dict(payload)
    result.pop("account_id", None)
    if "attachments" in result:
        result["attachments"] = [{**{key: value for key, value in item.items() if key != "content_base64"},
                                  "data_base64": item["content_base64"]} for item in result["attachments"]]
    return result


def forward_source(client, message_id):
    """Capture only immutable provider message content; labels and read state do not affect approval."""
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


def check_sender(identities, identity_id: str, from_address: str) -> dict:
    """The account identity that may send as ``from_address``; a mismatch, an unknown identity or one the engine would refuse
    (an automatic Bcc or Reply-To override) is denied before anything is queued."""
    identity = next((item for item in identities if isinstance(item, dict) and item.get("id") == identity_id), None)
    if identity is None:
        raise DomainError("gmail_sender_identity_denied", "identity_id is not an identity of the connected Gmail account")
    if str(identity.get("email", "")).lower() != from_address.lower():
        raise DomainError("sender_identity_mismatch", "from_address does not match the email of the chosen identity")
    if identity.get("bcc") or identity.get("replyTo"):
        raise DomainError("gmail_sender_identity_denied", "This identity has an automatic Bcc or Reply-To and cannot be used")
    return identity


def check_addresses(args) -> None:
    """Every sender and recipient address is well formed; the refusal names none of them."""
    for key in ("from_address", "to", "cc", "bcc"):
        value = args.get(key)
        for address in ([value] if isinstance(value, str) else value or ()):
            if not isinstance(address, str) or not _ADDRESS_PATTERN.fullmatch(address):
                raise DomainError("validation_error", "A sender or recipient address is not valid")


def check_attachments(attachments) -> None:
    total = 0
    for item in attachments or ():
        if not _FILENAME_PATTERN.fullmatch(item["filename"]) or not _MEDIA_TYPE_PATTERN.fullmatch(item["content_type"]):
            raise DomainError("validation_error", "An attachment has an invalid file name or content type")
        total += len(item["content_base64"])
        try:
            content = base64.b64decode(item["content_base64"], validate=True)
        except (binascii.Error, ValueError):
            raise DomainError("validation_error", f"Attachment {item['filename']} is not valid base64") from None
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise DomainError("validation_error", f"Attachment {item['filename']} does not match its sha256")
    if total > MAX_INLINE_ATTACHMENT_BASE64:
        raise DomainError("validation_error", "Combined inline attachment data exceeds the 1 MiB base64 limit")


class GmailOperations:
    """Registers the descriptors on the open registry and serves their handlers through the lazily asked engine client."""

    def __init__(self, runtime, host):
        self.runtime, self.host = runtime, host
        self.programs = runtime.programs
        self.gmail = GmailClient(host)

    # -- access ----------------------------------------------------------------------------------------------------
    def access(self, ctx, uow):
        """The one account gate: the installation owner, the configured ecosystem Ordubashy or an explicitly granted global
        worker, each holding the Global ``manage_gmail`` capability."""
        from qorqut.agents.worker_access import is_worker
        if ctx.project_id is not None or CAPABILITY not in ctx.global_capabilities:
            raise DomainError("forbidden", "Gmail requires the explicit Global account grant")
        installation = uow.repository("installation").get("service")
        if ctx.principal_kind == "human":
            if not installation or installation["owner_principal_id"] != ctx.principal_id:
                raise DomainError("forbidden", "The Gmail account belongs to the installation owner")
            return
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "The Gmail account is available only to the owner or an authorized global agent")
        if not installation:
            raise DomainError("forbidden", "Installation identity is unavailable")
        # A global capability is necessary but deliberately insufficient on its own: a generic ecosystem profile must not become a
        # private-mail proxy. Resolve from the authoritative profile, never from a caller field.
        profile, _ = self.runtime.resolver.profile(ctx.principal, connection=uow.connection)
        from qorqut.management import ManagementService
        coordinator = profile.data["role"]["id"] == "ordubashy" and ManagementService._coordinator(uow) == ctx.principal_id
        if (profile.data["status"] != "active" or profile.scope.kind != "ecosystem"
                or not (coordinator or is_worker(uow.connection, ctx.principal_id))):
            raise DomainError("forbidden", "Gmail requires the configured ecosystem Ordubashy or an authorized global worker")

    def client(self) -> GmailClient:
        """The engine client for the connected account; refuses with the one fixed message while Gmail is not connected."""
        self.gmail.account_id()
        return self.gmail

    def pin(self, client, wanted=None) -> str:
        """The connected account's id, checked against the account the caller named (if any); asks the engine nothing."""
        account_id = client.account_id()
        if wanted is not None and wanted != account_id:
            raise DomainError("gmail_account_mismatch", "account_id is not the connected Gmail account")
        return account_id

    def account(self, client, wanted=None) -> dict:
        """The engine's capability view of the connected account (the engine answers for the account named in the route)."""
        account_id = self.pin(client, wanted)
        capabilities = client.capabilities()
        return {**capabilities, "account_id": account_id}

    # -- registration ----------------------------------------------------------------------------------------------
    def register(self, registry) -> None:
        for name, (arguments, text) in READS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="read", supports_signoff=False, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, external_read=True, default_mode="allow",
                description=text, read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)))
        for name, (arguments, _, text) in MUTATIONS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="compound", supports_signoff=name in SENDING, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, default_mode="signoff" if name in SENDING else "allow",
                editable_fields=("subject", "body") if name in SENDING else (),
                revise=self.revise if name in SENDING else None, description=text,
                prepare=lambda ctx, args, options, uow, op=name: self.builder(op, ctx, args, options, uow).build(),
                apply=self.apply, validate_targets=self.validate_targets))

    # -- reads -----------------------------------------------------------------------------------------------------
    def read(self, op, ctx, args, uow):
        self.access(ctx, uow)
        client = self.client()
        if op == "gmail_capabilities_get":
            result = self.account(client)
        elif op == "gmail_receipt_get":
            result = self.receipt(client, args["request_id"], uow)
        else:
            self.pin(client, args.get("account_id"))
            if op == "gmail_identities_list":
                result = client.identities()
            elif op == "gmail_folders_list":
                result = client.folders()
            elif op == "gmail_messages_search":
                result = client.search(args)
            elif op == "gmail_message_get":
                result = readable(client.message(args["message_id"]), args.get("body_format", "text"))
            elif op == "gmail_thread_get":
                result = readable(client.thread(args["thread_id"], position=args.get("position"), limit=args.get("limit")),
                                  args.get("body_format", "text"))
            else:
                result = self.attachment(client, args)
        if not isinstance(result, dict) or len(json.dumps(plain(result), default=str)) > MAX_RESULT_BYTES:
            raise DomainError("external_result_invalid", "The email engine returned an invalid or oversized result")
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
        return {"state": row["state"], "attempts": row["attempts"], "operation": (ref or {}).get("gmail_operation"),
                "error_code": error.get("code") if isinstance(error, dict) else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def receipt(self, client, request_id, uow):
        job = self.job_state(uow, request_id)
        try:
            receipt = client.receipt(request_id)
        except DomainError as exc:
            if job is None or exc.code != "operation_unavailable":
                raise
            receipt = None          # the engine cannot be asked now; the job's own state is still worth reporting
        if receipt is None and job is None:
            raise DomainError("not_found", "The engine has no receipt for this request id")
        return {"request_id": request_id, "receipt": receipt, "job": job}

    @staticmethod
    def attachment(client, args):
        chunk = client.attachment(args["attachment_id"], args["message_id"], offset=args.get("offset", 0),
                                  limit=args.get("limit", MAX_ATTACHMENT_CHUNK))
        if not isinstance(chunk, dict) or not isinstance(chunk.get("content"), bytes):
            raise DomainError("external_result_invalid", "The email engine returned an invalid attachment chunk")
        headers = {str(key).lower(): value for key, value in (chunk.get("headers") or {}).items()}
        try:
            total, offset = int(headers["x-attachment-total"]), int(headers["x-attachment-offset"])
        except (KeyError, TypeError, ValueError):
            raise DomainError("external_result_invalid", "The email engine returned incomplete attachment range metadata") from None
        if total < 0 or offset < 0 or offset > total or offset + len(chunk["content"]) > total:
            raise DomainError("external_result_invalid", "The email engine returned invalid attachment range metadata")
        return {"message_id": args["message_id"], "attachment_id": args["attachment_id"], "total": total, "offset": offset,
                "next_offset": offset + len(chunk["content"]), "content_base64": base64.b64encode(chunk["content"]).decode()}

    # -- mutations -------------------------------------------------------------------------------------------------
    def require_worker(self, uow) -> None:
        """The trusted ``gmail.account_mutation`` worker is registered when Google is connected, not at startup. Without it
        nothing can be proposed, queued or sent; the refusal is fixed and names no caller data."""
        authority = getattr(self.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", NO_WORKER)
        try:
            authority.require_worker(authority.worker_id(PROGRAM, uow), None, uow)
        except DomainError:
            raise DomainError("operation_unavailable", NO_WORKER) from None

    def builder(self, op, ctx, args, options, uow):
        self.access(ctx, uow)
        if op in SENDING and ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Ask an authorized agent to propose the email, then approve its Signoff")
        if args.get("reply_message_id") and args.get("forward_message_id"):
            raise DomainError("validation_error", "A compose action cannot be both a reply and a forward")
        check_addresses(args)
        check_attachments(args.get("attachments"))
        if op in SENDING and ('\x00' in args['body'] or not args['body'].strip()
                              or not args['subject'].strip() or any(c in args['subject'] for c in '\r\n\x00')):
            raise DomainError('validation_error', 'Email requires a single-line subject and a nonempty body')
        client = self.client()
        self.require_worker(uow)
        capabilities = self.account(client, args.get("account_id"))
        args = {**plain(args), "account_id": capabilities["account_id"]}      # the frozen plan names the account it was made for
        advertised = capabilities.get("actions")
        action = ACTIONS[op]
        if not isinstance(advertised, list) or action not in advertised:
            raise DomainError("operation_unavailable", "The connected Gmail account does not advertise the requested capability")
        if op in COMPOSING:
            check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        builder = PlanBuilder(ctx, op, args, TITLES[op], namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("gmail_account", args["account_id"], op)
        builder.resources.append(label)
        shown = {key: value for key, value in plain(args).items() if key not in {"attachments"} and (op in SENDING or key != "body")}
        if "attachments" in args:
            shown["attachments"] = [{key: item[key] for key in ("filename", "content_type", "sha256")} for item in args["attachments"]]
        builder.previews.append(StructuredPreview(label, tuple(FieldChange(key, None, value) for key, value in shown.items())))
        job = {"scope": "global", "account_id": args["account_id"], "operation": op, "arguments": plain(args)}
        if op == 'gmail_forward':
            source = forward_source(client, args['forward_message_id'])
            job['source_digest'] = canonical_hash(source)
            sender = (source.get('from') or {}).get('emailAddress', {}).get('address', '')
            builder.effects.extend([
                'Source body:\n' + f"From: {sender}\nSubject: {source.get('subject') or ''}\n\n" + source['body']['content'],
                'Source attachments: ' + (', '.join(item.get('name', 'attachment') for item in source['attachments']) or 'None')])
        shown_lengths = (len(builder.resources), len(builder.previews), len(builder.effects))
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs, definition_extra={"gmail_operation": op})
        if op in SENDING:
            # Keep the queued job in the frozen plan, without exposing its machinery as a second email preview.
            del builder.resources[shown_lengths[0]:], builder.previews[shown_lengths[1]:], builder.effects[shown_lengths[2]:]
        builder.effects.append("Approving queues this email for sending. Saving edits does not send it." if op in SENDING else
                               "The email engine receives one named, idempotent account action after current authorization is "
                               "rechecked; an uncertain outcome is recovered from its receipt, never by sending again.")
        return builder

    def validate_targets(self, ctx, plan, uow):
        self.access(ctx, uow)
        if plan.operation_name in SENDING:
            args = plain(plan.arguments)
            self.runtime.registry.bind_arguments(plan.operation_name, args)
            if not isinstance(args.get('account_id'), str):
                raise DomainError('invalid_plan', 'Email plan names no account')
            capabilities = self.account(self.client(), args['account_id'])
            check_sender(capabilities.get('identities') or [], args['identity_id'], args['from_address'])
            jobs = [c for c in plan.changes if c.resource.resource_type == 'jobs']
            expected = {'scope': 'global', 'account_id': args['account_id'], 'operation': plan.operation_name, 'arguments': args}
            if plan.operation_name == 'gmail_forward':
                expected['source_digest'] = canonical_hash(forward_source(self.client(), args['forward_message_id']))
            if len(jobs) != 1 or plain(jobs[0].values.get('arguments_json')) != expected:
                raise DomainError('invalid_plan', 'Email job differs from the reviewed content')

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        args = {**plain(original.arguments), **changes}
        self.runtime.registry.bind_arguments(original.operation_name, args)
        return self.builder(original.operation_name, ctx, args, None, uow).build()

    @staticmethod
    def apply(ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {"job_id": next(change.resource.resource_id for change in plan.changes if change.resource.resource_type == "jobs")}
