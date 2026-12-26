"""The ``google_gmail_*`` account operations: policy, validation and the durable job boundary around the engine's account API.

A copy, for Gmail, of the Fastmail extension's ``fastmail_*`` operations (that extension is an optional add-on this package
must not import). Account mail has no Project. Every operation is Global, requires the ``manage_gmail`` capability and acts on
one connected Gmail account; sending and drafting name a real sending identity (``identity_id`` and the matching
``from_address``), checked against the account's own identity list before a job exists and again by the engine before anything
is sent.

Sending, replying and forwarding always require the owner's exact Signoff; only ``subject`` and ``body`` can be revised in the
shared message editor, recipients, sender and attachments stay frozen. Tidy changes (read, star, labels, archive, move, bin,
restore, drafts, labels as folders) need no Signoff. No tool deletes mail for good. A mutation queues one named background
job; the job id is the request id of the engine's idempotent ledger, so the outcome is read with ``google_gmail_receipt_get``.

The tools were named ``gmail_*``. A Signoff held, or a job queued, before the rename names the old tool, and still runs: the host's
one table of retired names (``qorqut.retired_operations``) says which old name is which tool. The queued job names the program's
own operation, the old name, because the program's frozen definition (what a queued job was approved under) must not change.
"""

from __future__ import annotations

import base64
from functools import cached_property
import json
import re

from qorqut.background.unconfirmed_send import unconfirmed_send_fields
from qorqut.outbound_files.mail import (MAX_GMAIL_BYTES, Outbox, attachments_schema, check_size, complete_attachment_sources,
                                        job_files, refuse_inline)
from qorqut.signoffs.mail_state import mail_job, mail_result, repeat_facts
from qorqut.signoffs.recipients import mail_facts
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import TEXT, PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, canonical_hash, plain

from qorqut import retired_operations

from .client import MAX_ATTACHMENT_CHUNK, GmailClient
from .readable import FORMATS, readable

CAPABILITY = "manage_gmail"
PROGRAM = "gmail.account_mutation"
QUEUE = "google"
MAX_RESULT_BYTES = 12 * 1024 * 1024
# One fixed refusal while the background worker of the send program is missing (set-up registers it); it names no caller data.
NO_WORKER = ("Gmail sending is not ready on this host. When the owner asks for it, run google_setup (action status) "
             "and follow what it returns.")

_ACCOUNT = {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,255}$"}
_REF = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": r"^[A-Za-z0-9_.:@/-]+$"}
_KEYWORDS = {"type": "array", "maxItems": 20, "uniqueItems": True,
             "items": {"type": "string", "minLength": 1, "maxLength": 64, "pattern": r"^\$?[A-Za-z0-9_-]+$"}}
# Addresses are checked in code (``check_addresses``) with a fixed message, not in the schemas: a schema is loaded into every
# agent start, and the pattern would repeat in five compose tools.
_ADDRESS = {"type": "string", "minLength": 3, "maxLength": 254}
_ADDRESS_PATTERN = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Za-z0-9.-]+$")
_EXPECTED = {"expected_state": {"type": "string", "minLength": 1, "maxLength": 200}}
# ``account_id`` is optional everywhere: with one connected account the host fills it in, a compose tool takes the account whose
# address is ``from_address``, and a receipt the account of its job. Otherwise several connected accounts need it named.
_COMPOSE_FIELDS = {
    "account_id": _ACCOUNT,
    "identity_id": {**_REF, "description": "From google_gmail_identities_list."},
    "from_address": _ADDRESS,
    "to": {"type": "array", "minItems": 1, "maxItems": 50, "items": _ADDRESS},
    "cc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "bcc": {"type": "array", "maxItems": 50, "items": _ADDRESS},
    "subject": {"type": "string", "minLength": 1, "maxLength": 998},
    "body": {"type": "string", "minLength": 1, "maxLength": 50_000},
    "attachments": attachments_schema("About 18 MiB together at most, forwarded files included.")}
_COMPOSE_REQUIRED = ("identity_id", "from_address", "to", "subject", "body")

# An agent reads the words of a message; ``source`` returns the body exactly as the provider holds it.
_BODY_FORMAT = {"type": "string", "enum": list(FORMATS), "default": "text"}

# Tool descriptions are loaded into every start of an agent that has these tools: short and factual.
READS = {
    "google_gmail_capabilities_get": (schema({"account_id": _ACCOUNT}), "A connected Gmail account: supported actions, labels "
                                         "(folders) with their state, sending identities. When several accounts are connected, "
                                         "a call without account_id lists them; every other tool then needs account_id."),
    "google_gmail_identities_list": (schema({"account_id": _ACCOUNT}), "The sending identities (id, name, email). Compose tools need identity_id and its "
                                        "from_address."),
    "google_gmail_folders_list": (schema({"account_id": _ACCOUNT}), "Labels and the ARCHIVE folder with their ids, and the state that folder changes need "
                                     "as expected_state."),
    "google_gmail_messages_search": (schema({
        "account_id": _ACCOUNT, "q": TEXT, "from": _ADDRESS, "to": _ADDRESS, "subject": TEXT, "in_mailbox": _REF,
        "has_keyword": {"type": "string", "minLength": 1, "maxLength": 64}, "before": TEXT, "after": TEXT,
        "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "position": {"type": "integer", "minimum": 0}}),
        "Search messages. Ids only, newest first, at most 100 per page. in_mailbox and has_keyword take label ids."),
    "google_gmail_message_get": (schema({"account_id": _ACCOUNT, "message_id": _REF, "body_format": _BODY_FORMAT}, ("message_id",)),
                          "Read one message and its expected_state (needed for changes). HTML becomes text; body_format "
                          "source keeps the original."),
    "google_gmail_thread_get": (schema({"account_id": _ACCOUNT, "thread_id": _REF, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                                 "position": {"type": "integer", "minimum": 0}, "body_format": _BODY_FORMAT}, ("thread_id",)),
                         "Read one thread's message ids, at most 100 per page."),
    "google_gmail_attachment_get": (schema({"account_id": _ACCOUNT, "attachment_id": _REF, "message_id": _REF, "offset": {"type": "integer", "minimum": 0},
                                     "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ATTACHMENT_CHUNK}},
                                    ("attachment_id", "message_id")),
                             "Read one attachment range as base64, at most 5 MiB; continue at next_offset."),
    "google_gmail_receipt_get": (schema({"account_id": _ACCOUNT, "request_id": _REF}, ("request_id",)), "The outcome of a change by its job_id. For a mail, `mail` says: draft saved, queued, sent (sent_id), "
                                 "failed, cancelled or not known."),
}
# operation -> (arguments, engine action, description)
MUTATIONS = {
    "google_gmail_message_update": (schema({
        "account_id": _ACCOUNT, "message_id": _REF, "add_keywords": _KEYWORDS, "remove_keywords": _KEYWORDS,
        "move_to_folder_id": _REF, "trash": {"type": "boolean"}, "restore": {"type": "boolean"}, "seen": {"type": "boolean"},
        "flagged": {"type": "boolean"}, **_EXPECTED}, ("message_id", "expected_state")), "message_update",
        "Mark read (seen), star (flagged), add or remove labels (add_keywords, remove_keywords: label ids), move to a label or "
        "ARCHIVE (move_to_folder_id), bin (trash) or restore. Needs expected_state. Never deletes for good. Returns job_id."),
    "google_gmail_folder_create": (schema({"account_id": _ACCOUNT, "name": {"type": "string", "minLength": 1, "maxLength": 100}},
                                   ("name",)), "folder_create", "Create a label. Returns job_id."),
    "google_gmail_folder_update": (schema({"account_id": _ACCOUNT, "folder_id": _REF, "name": {"type": "string", "minLength": 1,
                                    "maxLength": 100}, **_EXPECTED}, ("folder_id", "name", "expected_state")),
                            "folder_update", "Rename a label (needs expected_state). Returns job_id."),
    "google_gmail_folder_delete": (schema({"account_id": _ACCOUNT, "folder_id": _REF, **_EXPECTED},
                                   ("folder_id", "expected_state")), "folder_delete",
                            "Delete a label; its messages stay (needs expected_state). Returns job_id."),
    "google_gmail_draft_create": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF, "forward_message_id": _REF}, _COMPOSE_REQUIRED),
                           "create_draft", "Save a draft from a sending identity. Sends nothing. Returns job_id."),
    "google_gmail_draft_update": (schema({**_COMPOSE_FIELDS, "message_id": _REF, "reply_message_id": _REF, "forward_message_id": _REF,
                                   **_EXPECTED}, (*_COMPOSE_REQUIRED, "message_id", "expected_state")),
                           "update_draft", "Replace one draft's content (message_id: the draft; needs expected_state). "
                                           "Sends nothing. Returns job_id."),
    "google_gmail_send": (schema(_COMPOSE_FIELDS, _COMPOSE_REQUIRED), "send",
                   "Send a new message. The owner must approve the exact recipients, subject and body first (Signoff)."),
    "google_gmail_reply": (schema({**_COMPOSE_FIELDS, "reply_message_id": _REF}, (*_COMPOSE_REQUIRED, "reply_message_id")), "send",
                    "Send a reply to reply_message_id; same owner approval."),
    "google_gmail_forward": (schema({**_COMPOSE_FIELDS, "forward_message_id": _REF}, (*_COMPOSE_REQUIRED, "forward_message_id")), "send",
                      "Forward forward_message_id with its original body and attachments; same owner approval."),
}
SENDING = frozenset({"google_gmail_send", "google_gmail_reply", "google_gmail_forward"})
COMPOSING = frozenset({"google_gmail_draft_create", "google_gmail_draft_update", *SENDING})
OLD_SENDING = frozenset(retired_operations.old_name(name) for name in SENDING)


def canonical(name: str) -> str:
    """The tool ``name`` stands for: a name from before the rename is its tool."""
    return retired_operations.canonical(name)


def job_operation(name: str) -> str:
    """The operation a queued job names for the tool ``name``: the name the tool had before the rename, which is what the
    program's frozen definition lists."""
    return retired_operations.old_name(canonical(name))


# operation -> engine action, under the tool's name and under the name it had before the rename (a job names the old one)
ACTIONS = {**{name: entry[1] for name, entry in MUTATIONS.items()},
           **{job_operation(name): entry[1] for name, entry in MUTATIONS.items()}}
EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
TITLES = {"google_gmail_send": "Send Gmail message", "google_gmail_reply": "Reply by Gmail", "google_gmail_forward": "Forward Gmail message",
          "google_gmail_draft_create": "Save Gmail draft", "google_gmail_draft_update": "Update Gmail draft",
          "google_gmail_message_update": "Change Gmail message", "google_gmail_folder_create": "Create Gmail label",
          "google_gmail_folder_update": "Rename Gmail label", "google_gmail_folder_delete": "Delete Gmail label"}
OPERATIONS = (*READS, *MUTATIONS)


def catalog_entries() -> tuple[CatalogEntry, ...]:
    """Operation metadata, declared before the registry opens (the descriptors themselves are built at install)."""
    return (*(CatalogEntry(name, False, "read", EXPOSURE, False) for name in READS),
            *(CatalogEntry(name, name in SENDING, "compound", EXPOSURE, False, proof=name in SENDING)
              for name in MUTATIONS))


def native_payload(payload: dict, attachments=()) -> dict:
    """The typed engine action fields. The tool names each attached file by its source; ``attachments`` are those files'
    fixed copies as the engine takes them."""
    result = dict(payload)
    result.pop("account_id", None)
    if result.get("attachments"):
        result["attachments"] = list(attachments)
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
        raise DomainError("google_sender_identity_denied", "identity_id is not an identity of this Gmail account")
    if str(identity.get("email", "")).lower() != from_address.lower():
        raise DomainError("sender_identity_mismatch", "from_address does not match the email of the chosen identity")
    if identity.get("bcc") or identity.get("replyTo"):
        raise DomainError("google_sender_identity_denied", "This identity has an automatic Bcc or Reply-To and cannot be used")
    return identity


def check_addresses(args) -> None:
    """Every sender and recipient address is well formed; the refusal names none of them."""
    for key in ("from_address", "to", "cc", "bcc"):
        value = args.get(key)
        for address in ([value] if isinstance(value, str) else value or ()):
            if not isinstance(address, str) or not _ADDRESS_PATTERN.fullmatch(address):
                raise DomainError("validation_error", "A sender or recipient address is not valid")


class GmailOperations:
    """Registers the descriptors on the open registry and serves their handlers through the lazily asked engine client."""

    def __init__(self, runtime, host):
        self.runtime, self.host = runtime, host
        self.programs = runtime.programs
        self.gmail = GmailClient(host)

    @cached_property
    def outbox(self):
        return Outbox.of(self.runtime, "google")

    # -- access ----------------------------------------------------------------------------------------------------
    def access(self, ctx, uow):
        """The one account gate: the installation owner, the configured ecosystem Ordubashy or an explicitly granted global
        worker, each holding the Global ``manage_gmail`` capability."""
        from qorqut.agents.session_access import is_session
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
                or not (coordinator or is_session(uow.connection, ctx.principal_id))):
            raise DomainError("forbidden", "Gmail requires the configured ecosystem Ordubashy or a session started with it")

    def client(self, wanted=None, sender=None) -> GmailClient:
        """The engine client of the account the caller named; without one, of the account whose address is ``sender``, or of
        the only connected account. Asks the engine nothing. Refuses with fixed messages: Gmail not connected, not a
        connected account, or several accounts and none named."""
        if wanted is None and sender is not None:
            wanted = next((item["account_id"] for item in self.gmail.connections()
                           if str(item.get("email", "")).lower() == str(sender).lower()), None)
        return self.gmail.at(self.gmail.at(wanted).account_id())

    @staticmethod
    def account(client) -> dict:
        """The engine's capability view of the client's account (the engine answers for the account named in the route)."""
        return {**client.capabilities(), "account_id": client.account_id()}

    def accounts(self, args) -> dict | None:
        """The connected accounts, for a capabilities call that names none of several."""
        found = self.gmail.connections()
        if args.get("account_id") is not None or len(found) < 2:
            return None
        return {"accounts": [{"account_id": item["account_id"], "email": item.get("email")} for item in found],
                "note": "Several Gmail accounts are connected. Give account_id to every google_gmail tool."}

    def account_view(self, client, uow):
        """The account's capability view, asked once per read unit: ``prepare`` and ``validate_targets`` of one proposal both
        ask it while the engine's read unit is open, so the second uses the first's answer. The unit's memo ends with the
        unit, and a write unit (the owner's approval) never reads it, so approval asks the engine again."""
        memo = getattr(uow, "memo", None) if not getattr(uow, "writable", True) else None
        key = ("gmail_account", id(self), client.account_id())
        if memo is not None and key in memo:
            return memo[key]
        capabilities = self.account(client)
        if memo is not None:
            memo[key] = capabilities
        return capabilities

    # -- registration ----------------------------------------------------------------------------------------------
    def register(self, registry) -> None:
        # Every Gmail read asks the engine; only the account check (and, for the receipt, the job row it reports) needs the
        # store. Each read therefore names the outside handler: the check runs in one short unit, the engine is asked after
        # it, and ``read`` stays the same handler for the callers that read inside a unit of their own.
        for name, (arguments, text) in READS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="read", supports_signoff=False, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, external_read=True, default_mode="allow",
                description=text, read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow),
                read_outside=lambda ctx, args, options, op=name: self.read_outside(op, ctx, args)))
        for name, (arguments, _, text) in MUTATIONS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="compound", supports_signoff=name in SENDING, scope_kinds={"global"},
                resolve_namespace=lambda c, a: "global", global_capability=CAPABILITY, default_mode="signoff" if name in SENDING else "allow",
                editable_fields=("subject", "body") if name in SENDING else (),
                revise=self.revise if name in SENDING else None, sends=name in SENDING, description=text,
                complete_references=complete_attachment_sources if name in COMPOSING else None,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets))

    # -- reads -----------------------------------------------------------------------------------------------------
    def read(self, op, ctx, args, uow):
        self.access(ctx, uow)
        listed = self.accounts(args) if op == "google_gmail_capabilities_get" else None
        if listed is not None:
            return self.checked(listed)
        if op == "google_gmail_receipt_get":
            client = self.receipt_client(args, uow)
            return self.checked(self.receipt(client, args["request_id"], uow))
        return self.checked(self.fetch(op, ctx, args, self.client(args.get("account_id"))))

    def read_outside(self, op, ctx, args):
        """The same answer as ``read``, in the same order: the account check and the client's not-connected refusal (which
        reads no store) run in one short unit, which is closed before the engine is asked, so a slow engine holds no pooled
        connection and no read snapshot. The receipt's job row is read in that same short unit; every result, error and
        check is exactly the in-unit handler's, only the unit's lifetime differs."""
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
            listed = self.accounts(args) if op == "google_gmail_capabilities_get" else None
            if listed is not None:
                return self.checked(listed)
            receipted = op == "google_gmail_receipt_get"
            client = self.receipt_client(args, uow) if receipted else self.client(args.get("account_id"))
            job = self.job_state(uow, args["request_id"]) if receipted else None
            row = mail_job(uow, PROGRAM, args["request_id"]) if receipted else None
        if receipted:
            return self.checked(self.receipt_outside(client, args["request_id"], job, row))
        return self.checked(self.fetch(op, ctx, args, client))

    def fetch(self, op, ctx, args, client):
        """The engine call behind one read: no database work, so it runs in the caller's unit (``read``) or after it
        (``read_outside``)."""
        if op == "google_gmail_capabilities_get":
            return self.account(client)
        if op == "google_gmail_identities_list":
            return client.identities()
        if op == "google_gmail_folders_list":
            return client.folders()
        if op == "google_gmail_messages_search":
            return client.search({key: value for key, value in args.items() if key != "account_id"})
        if op == "google_gmail_message_get":
            return readable(client.message(args["message_id"]), args.get("body_format", "text"))
        if op == "google_gmail_thread_get":
            return readable(client.thread(args["thread_id"], position=args.get("position"), limit=args.get("limit")),
                            args.get("body_format", "text"))
        return self.attachment(client, args)

    @staticmethod
    def checked(result):
        if not isinstance(result, dict) or len(json.dumps(plain(result), default=str)) > MAX_RESULT_BYTES:
            raise DomainError("external_result_invalid", "The email engine returned an invalid or oversized result")
        return plain(result)

    def receipt_client(self, args, uow):
        """The client of the account the request belongs to. The job of an account that is no longer connected keeps its
        account: the engine cannot be asked for it, and the job's own state is reported."""
        account = self.job_account(uow, args["request_id"]) if args.get("account_id") is None and self.gmail.connections() else None
        return self.gmail.at(account) if account is not None else self.client(args.get("account_id"))

    @staticmethod
    def job_account(uow, request_id):
        """The account one of this extension's mutation jobs was made for, or None for any other id."""
        row = uow.connection.execute("SELECT arguments_json FROM jobs WHERE id=? AND kind=?", (request_id, PROGRAM)).fetchone()
        if row is None:
            return None
        value = row["arguments_json"]
        return ((json.loads(value) if isinstance(value, (str, bytes)) else value) or {}).get("account_id")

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
        return self.receipt_result(self.job_state(uow, request_id), mail_job(uow, PROGRAM, request_id), request_id, client)

    def receipt_outside(self, client, request_id, job, row):
        """``receipt`` for the outside handler: the job row was read in the check's short unit; the engine is asked after
        it."""
        return self.receipt_result(job, row, request_id, client)

    @staticmethod
    def receipt_result(job, row, request_id, client):
        try:
            receipt = client.receipt(request_id)
        except DomainError as exc:
            if job is None or exc.code not in {"operation_unavailable", "google_account_mismatch"}:
                raise
            receipt = None          # the engine cannot be asked now; the job's own state is still worth reporting
        if receipt is None and job is None:
            raise DomainError("not_found", "The engine has no receipt for this request id")
        operation = canonical((job or {}).get("operation"))
        words = mail_result(row, operation, receipt, tool="google_gmail") if operation in COMPOSING else {}
        return {**words, "request_id": request_id, "receipt": receipt, "job": job}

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

    def builder(self, op, ctx, args, options, uow, files=None, account=None):
        """``files`` are the fixed copies an earlier proposal of this mail made; without them the files are copied now.
        ``account`` is the account that proposal was made for."""
        name, op = op, canonical(op)           # a plan keeps the name it is made under; its tool is what decides
        self.access(ctx, uow)
        if op in SENDING and ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Ask an authorized agent to propose the email, then approve its Signoff")
        if args.get("reply_message_id") and args.get("forward_message_id"):
            raise DomainError("validation_error", "A compose action cannot be both a reply and a forward")
        check_addresses(args)
        if op in SENDING and ('\x00' in args['body'] or not args['body'].strip()
                              or not args['subject'].strip() or any(c in args['subject'] for c in '\r\n\x00')):
            raise DomainError('validation_error', 'Email requires a single-line subject and a nonempty body')
        client = self.client(account or args.get("account_id"), args.get("from_address"))
        self.require_worker(uow)
        capabilities = self.account_view(client, uow)
        account_id = capabilities["account_id"]      # the account this plan was made for; pinned in the job, never added to the plan's arguments
        args = plain(args)                           # the plan carries exactly the caller's arguments (the engine checks their hash)
        advertised = capabilities.get("actions")
        action = ACTIONS[op]
        if not isinstance(advertised, list) or action not in advertised:
            raise DomainError("operation_unavailable", "The connected Gmail account does not advertise the requested capability")
        if op in COMPOSING:
            check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        source = forward_source(client, args['forward_message_id']) if op == 'google_gmail_forward' else None
        if files is None:
            files = []
            if args.get("attachments"):
                self.outbox.prune(uow, PROGRAM)
                files = self.outbox.freeze(ctx, args["attachments"], uow)
        elif files:
            self.outbox.verify(files)
        if op in COMPOSING:
            quoted = source["body"]["content"] if source else ""
            check_size(files, [item.get("size") for item in (source or {}).get("attachments", ())], args["body"] + quoted,
                       assembled_limit=MAX_GMAIL_BYTES)
        builder = PlanBuilder(ctx, name, args, TITLES[op], namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("gmail_account", account_id, name)
        builder.resources.append(label)
        shown = {"account_id": account_id, **{key: value for key, value in args.items() if key not in {"attachments"} and (op in SENDING or key != "body")}}
        if "attachments" in args:
            shown["attachments"] = files
        job = {"scope": "global", "account_id": account_id, "operation": job_operation(name), "arguments": args}
        warning = unconfirmed_send_fields(uow, PROGRAM, job) if op in SENDING else ()
        builder.previews.append(StructuredPreview(label, (*warning, *(FieldChange(key, None, value) for key, value in shown.items()))))
        if source is not None:
            job['source_digest'] = canonical_hash(source)
            sender = (source.get('from') or {}).get('emailAddress', {}).get('address', '')
            builder.effects.extend([
                'Source body:\n' + f"From: {sender}\nSubject: {source.get('subject') or ''}\n\n" + source['body']['content'],
                'Source attachments: ' + (', '.join(item.get('name', 'attachment') for item in source['attachments']) or 'None')])
        shown_lengths = (len(builder.resources), len(builder.previews), len(builder.effects))
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"gmail_operation": job_operation(name), **({"mail_files": files} if files else {})})
        if op in SENDING:
            # Keep the queued job in the frozen plan, without exposing its machinery as a second email preview.
            del builder.resources[shown_lengths[0]:], builder.previews[shown_lengths[1]:], builder.effects[shown_lengths[2]:]
        builder.effects.append("Approving queues this email for sending. Saving edits does not send it." if op in SENDING else
                               "The email engine receives one named, idempotent account action after current authorization is "
                               "rechecked; an uncertain outcome is recovered from its receipt, never by sending again.")
        return builder

    def prepare(self, op, ctx, args, options, uow):
        builder = self.builder(op, ctx, args, options, uow)
        if canonical(op) in SENDING:
            client = self.client(args.get("account_id"), args.get("from_address"))
            account = self.account_view(client, uow)
            for fact in mail_facts(client, args, account, readable):
                builder.fact(*fact)
            for label, text, at in repeat_facts(uow, client, account, args, program=PROGRAM, operations=sorted(SENDING),
                                                replaces=getattr(options, "supersedes_signoff_id", None)):
                builder.fact(label, text, at, answer=True)
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self.access(ctx, uow)
        op = canonical(plan.operation_name)
        if op in SENDING:
            args = plain(plan.arguments)
            refuse_inline(args)
            self.runtime.registry.bind_arguments(op, args)
            jobs = [c for c in plan.changes if c.resource.resource_type == 'jobs']
            if len(jobs) != 1:
                raise DomainError('invalid_plan', 'Email job differs from the reviewed content')
            account_id = (plain(jobs[0].values.get('arguments_json')) or {}).get('account_id')
            if not isinstance(account_id, str) or args.get('account_id', account_id) != account_id:
                raise DomainError('invalid_plan', 'Email plan names no account')
            client = self.client(account_id)
            capabilities = self.account_view(client, uow)
            check_sender(capabilities.get('identities') or [], args['identity_id'], args['from_address'])
            expected = {'scope': 'global', 'account_id': account_id, 'operation': job_operation(op), 'arguments': args}
            if op == 'google_gmail_forward':
                expected['source_digest'] = canonical_hash(forward_source(client, args['forward_message_id']))
            if plain(jobs[0].values.get('arguments_json')) != expected:
                raise DomainError('invalid_plan', 'Email job differs from the reviewed content')
            if args.get('attachments'):
                self.outbox.verify(job_files(plain(jobs[0].values), args))

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        args = {**plain(original.arguments), **changes}
        self.runtime.registry.bind_arguments(canonical(original.operation_name), args)
        job = next(change for change in original.changes if change.resource.resource_type == "jobs")
        files = job_files(plain(job.values), args)
        return self.builder(original.operation_name, ctx, args, None, uow, files=files,
                            account=plain(job.values)["arguments_json"]["account_id"]).build()

    @staticmethod
    def apply(ctx, plan, uow):
        apply_records(ctx, plan, uow)
        job_id = next(change.resource.resource_id for change in plan.changes if change.resource.resource_type == "jobs")
        # A draft is not saved yet when this answers: google_gmail_receipt_get says when it is.
        return {"job_id": job_id, **({"state": "queued"} if canonical(plan.operation_name) in COMPOSING else {})}
