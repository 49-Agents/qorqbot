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
NO_WORKER = "Gmail sending is not ready on this host. When the owner asks for it, run google_setup (action status) and follow what it returns."
INVALID_RESULT = "external_result_invalid"
MISMATCH = "Email job differs from the reviewed content"


def _string(longest, shortest=1, **extra):
    return {"type": "string", "minLength": shortest, "maxLength": longest, **extra}


def _integer(minimum, **extra):
    return {"type": "integer", "minimum": minimum, **extra}


# account_id is optional everywhere: the host fills in the only or the matching account.
_ACCOUNT = {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,255}$"}
_REF = _string(255, pattern=r"^[A-Za-z0-9_.:@/-]+$")
_KEYWORDS = {"type": "array", "maxItems": 20, "uniqueItems": True, "items": _string(64, pattern=r"^\$?[A-Za-z0-9_-]+$")}
# Checked in code: a pattern in the schema would repeat in every agent start.
_ADDRESS = _string(254, 3)
_ADDRESS_PATTERN = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Za-z0-9.-]+$")
_EXPECTED = {"expected_state": _string(200)}
_RECIPIENTS = {"type": "array", "maxItems": 50, "items": _ADDRESS}
_COMPOSE = {"identity_id": {**_REF, "description": "From google_gmail_identities_list."}, "from_address": _ADDRESS,
    "to": {"type": "array", "minItems": 1, "maxItems": 50, "items": _ADDRESS}, "cc": _RECIPIENTS, "bcc": _RECIPIENTS,
    "subject": _string(998), "body": _string(50_000),
    "attachments": attachments_schema("About 18 MiB together at most, forwarded files included.")}
_REQUIRED = ("identity_id", "from_address", "to", "subject", "body")
_BODY_FORMAT = {"type": "string", "enum": list(FORMATS), "default": "text"}
_PAGE = {"limit": _integer(1, maximum=100), "position": _integer(0)}


def _schema(properties=(), required=()):
    return schema({"account_id": _ACCOUNT, **dict(properties)}, required)


def _compose(*references, **extra):
    return {**_COMPOSE, **dict.fromkeys(references, _REF), **extra}


READS = {
    "google_gmail_capabilities_get": (_schema(), "A connected Gmail account: supported actions, labels (folders) with their state, sending identities. When several accounts are connected, a call without account_id lists them; every other tool then needs account_id."),
    "google_gmail_identities_list": (_schema(), "The sending identities (id, name, email). Compose tools need identity_id and its from_address."),
    "google_gmail_folders_list": (_schema(), "Labels and the ARCHIVE folder with their ids, and the state that folder changes need as expected_state."),
    "google_gmail_messages_search": (_schema({
        "q": TEXT, "from": _ADDRESS, "to": _ADDRESS, "subject": TEXT, "in_mailbox": _REF, "has_keyword": _string(64),
        "before": TEXT, "after": TEXT, **_PAGE}), "Search messages. Ids only, newest first, at most 100 per page. in_mailbox and has_keyword take label ids."),
    "google_gmail_message_get": (_schema({"message_id": _REF, "body_format": _BODY_FORMAT}, ("message_id",)),
                                 "Read one message and its expected_state (needed for changes). HTML becomes text; body_format source keeps the original."),
    "google_gmail_thread_get": (_schema({"thread_id": _REF, **_PAGE, "body_format": _BODY_FORMAT}, ("thread_id",)),
                                "Read one thread's message ids, at most 100 per page."),
    "google_gmail_attachment_get": (_schema({"attachment_id": _REF, "message_id": _REF, "offset": _integer(0),
                                             "limit": _integer(1, maximum=MAX_ATTACHMENT_CHUNK)}, ("attachment_id", "message_id")),
                                    "Read one attachment range as base64, at most 5 MiB; continue at next_offset."),
    "google_gmail_receipt_get": (_schema({"request_id": _REF}, ("request_id",)), "The outcome of a change by its job_id. For a mail, `mail` says: draft saved, queued, sent (sent_id), failed, cancelled or not known."),
}
# operation -> (arguments, engine action, description)
MUTATIONS = {"google_gmail_message_update": (_schema({
        "message_id": _REF, "add_keywords": _KEYWORDS, "remove_keywords": _KEYWORDS, "move_to_folder_id": _REF,
        "trash": {"type": "boolean"}, "restore": {"type": "boolean"}, "seen": {"type": "boolean"},
        "flagged": {"type": "boolean"}, **_EXPECTED}, ("message_id", "expected_state")), "message_update",
        "Mark read (seen), star (flagged), add or remove labels (add_keywords, remove_keywords: label ids), move to a label or ARCHIVE (move_to_folder_id), bin (trash) or restore. Needs expected_state. Never deletes for good. Returns job_id."),
    "google_gmail_folder_create": (_schema({"name": _string(100)}, ("name",)), "folder_create", "Create a label. Returns job_id."),
    "google_gmail_folder_update": (_schema({"folder_id": _REF, "name": _string(100), **_EXPECTED}, ("folder_id", "name", "expected_state")),
                                   "folder_update", "Rename a label (needs expected_state). Returns job_id."),
    "google_gmail_folder_delete": (_schema({"folder_id": _REF, **_EXPECTED}, ("folder_id", "expected_state")), "folder_delete",
                                   "Delete a label; its messages stay (needs expected_state). Returns job_id."),
    "google_gmail_draft_create": (_schema(_compose("reply_message_id", "forward_message_id"), _REQUIRED), "create_draft",
                                  "Save a draft from a sending identity. Sends nothing. Returns job_id."),
    "google_gmail_draft_update": (_schema(_compose("message_id", "reply_message_id", "forward_message_id", **_EXPECTED),
                                          (*_REQUIRED, "message_id", "expected_state")), "update_draft",
                                  "Replace one draft's content (message_id: the draft; needs expected_state). Sends nothing. Returns job_id."),
    "google_gmail_send": (_schema(_COMPOSE, _REQUIRED), "send",
                          "Send a new message. The owner must approve the exact recipients, subject and body first (Signoff)."),
    "google_gmail_reply": (_schema(_compose("reply_message_id"), (*_REQUIRED, "reply_message_id")), "send",
                           "Send a reply to reply_message_id; same owner approval."),
    "google_gmail_forward": (_schema(_compose("forward_message_id"), (*_REQUIRED, "forward_message_id")), "send",
                             "Forward forward_message_id with its original body and attachments; same owner approval."),}
SENDING = frozenset({"google_gmail_send", "google_gmail_reply", "google_gmail_forward"})
COMPOSING = frozenset({"google_gmail_draft_create", "google_gmail_draft_update", *SENDING})
OLD_SENDING = frozenset(retired_operations.old_name(name) for name in SENDING)


def canonical(name: str) -> str:
    return retired_operations.canonical(name)


def job_operation(name: str) -> str:
    # Queued jobs and the frozen program definition use the pre-rename name.
    return retired_operations.old_name(canonical(name))


ACTIONS = {rename(tool): entry[1] for rename in (str, job_operation) for tool, entry in MUTATIONS.items()}
EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
TITLES = {"google_gmail_send": "Send Gmail message", "google_gmail_reply": "Reply by Gmail", "google_gmail_forward": "Forward Gmail message",
          "google_gmail_draft_create": "Save Gmail draft", "google_gmail_draft_update": "Update Gmail draft",
          "google_gmail_message_update": "Change Gmail message", "google_gmail_folder_create": "Create Gmail label",
          "google_gmail_folder_update": "Rename Gmail label", "google_gmail_folder_delete": "Delete Gmail label"}
OPERATIONS = (*READS, *MUTATIONS)


def catalog_entries() -> tuple[CatalogEntry, ...]:
    return (*(CatalogEntry(name, False, "read", EXPOSURE, False) for name in READS),
            *(CatalogEntry(name, name in SENDING, "compound", EXPOSURE, False, proof=name in SENDING) for name in MUTATIONS))


def native_payload(payload: dict, attachments=()) -> dict:
    result = {key: value for key, value in payload.items() if key != "account_id"}
    if result.get("attachments"):
        result["attachments"] = list(attachments)
    return result


def _mapping(value):
    return value if isinstance(value, dict) else {}


def forward_source(client, message_id):
    message = _mapping(_mapping(client.message(message_id)).get("message"))
    body, files = _mapping(message.get("body")), message.get("attachments")
    if (not isinstance(_mapping(message.get("from")).get("emailAddress"), dict)
            or not isinstance(message.get("subject"), str) or message.get("id") != message_id
            or message.get("bodyTruncated") is not False or not isinstance(body.get("content"), str)
            or not isinstance(files, list)
            or any(not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in files)):
        raise DomainError("invalid_plan", "The complete forwarded message is unavailable")
    return {key: message.get(key) for key in ("id", "from", "subject", "body", "attachments")}


def check_sender(identities, identity_id: str, from_address: str) -> dict:
    identity = next((item for item in identities if isinstance(item, dict) and item.get("id") == identity_id), None)
    if identity is None:
        raise DomainError("google_sender_identity_denied", "identity_id is not an identity of this Gmail account")
    if str(identity.get("email", "")).lower() != from_address.lower():
        raise DomainError("sender_identity_mismatch", "from_address does not match the email of the chosen identity")
    if identity.get("bcc") or identity.get("replyTo"):
        raise DomainError("google_sender_identity_denied", "This identity has an automatic Bcc or Reply-To and cannot be used")
    return identity


def check_addresses(args) -> None:
    for key in ("from_address", "to", "cc", "bcc"):
        value = args.get(key)
        for address in [value] if isinstance(value, str) else value or ():
            if not isinstance(address, str) or not _ADDRESS_PATTERN.fullmatch(address):
                raise DomainError("validation_error", "A sender or recipient address is not valid")


def _decoded(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _job_row(uow, columns, request_id):
    return uow.connection.execute(f"SELECT {columns} FROM jobs WHERE id=? AND kind=?", (request_id, PROGRAM)).fetchone()


def _job_change(plan):
    return next(change for change in plan.changes if change.resource.resource_type == "jobs")


class GmailOperations:
    def __init__(self, runtime, host):
        self.runtime, self.host = runtime, host
        self.programs = runtime.programs
        self.gmail = GmailClient(host)

    @cached_property
    def outbox(self):
        return Outbox.of(self.runtime, "google")

    def access(self, ctx, uow):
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
        # The capability alone is not enough: decide from the authoritative profile, never from a caller field.
        profile, _ = self.runtime.resolver.profile(ctx.principal, connection=uow.connection)
        from qorqut.management import ManagementService
        coordinator = profile.data["role"]["id"] == "ordubashy" and ManagementService._coordinator(uow) == ctx.principal_id
        if (profile.data["status"] != "active" or profile.scope.kind != "ecosystem"
                or not (coordinator or is_session(uow.connection, ctx.principal_id))):
            raise DomainError("forbidden", "Gmail requires the configured ecosystem Ordubashy or a session started with it")

    def client(self, wanted=None, sender=None) -> GmailClient:
        if wanted is None and sender is not None:
            wanted = next((item["account_id"] for item in self.gmail.connections()
                           if str(item.get("email", "")).lower() == str(sender).lower()), None)
        return self.gmail.at(self.gmail.at(wanted).account_id())

    @staticmethod
    def account(client) -> dict:
        return {**client.capabilities(), "account_id": client.account_id()}

    def accounts(self, args) -> dict | None:
        found = self.gmail.connections()
        if args.get("account_id") is not None or len(found) < 2:
            return None
        return {"accounts": [{"account_id": item["account_id"], "email": item.get("email")} for item in found],
                "note": "Several Gmail accounts are connected. Give account_id to every google_gmail tool."}

    def account_view(self, client, uow):
        # Memoised in a read unit only, so an approval (a write unit) asks the engine again.
        memo = None if getattr(uow, "writable", True) else getattr(uow, "memo", None)
        key = ("gmail_account", id(self), client.account_id())
        if memo is not None and key in memo:
            return memo[key]
        capabilities = self.account(client)
        if memo is not None:
            memo[key] = capabilities
        return capabilities

    def register(self, registry) -> None:
        common = {"scope_kinds": {"global"}, "resolve_namespace": lambda c, a: "global", "global_capability": CAPABILITY}
        for name, (arguments, text) in READS.items():
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="read", supports_signoff=False, external_read=True, default_mode="allow",
                description=text, read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow),
                read_outside=lambda ctx, args, options, op=name: self.read_outside(op, ctx, args), **common))
        for name, (arguments, _, text) in MUTATIONS.items():
            sends = name in SENDING
            registry.register(OperationDescriptor(
                name, arguments, effect_kind="compound", supports_signoff=sends, default_mode="signoff" if sends else "allow",
                editable_fields=("subject", "body") if sends else (), revise=self.revise if sends else None, sends=sends,
                description=text, complete_references=complete_attachment_sources if name in COMPOSING else None,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets, **common))

    def read(self, op, ctx, args, uow):
        self.access(ctx, uow)
        if op == "google_gmail_capabilities_get" and (listed := self.accounts(args)) is not None:
            return self.checked(listed)
        if op == "google_gmail_receipt_get":
            return self.checked(self.receipt(self.receipt_client(args, uow), args["request_id"], uow))
        return self.checked(self.fetch(op, ctx, args, self.client(args.get("account_id"))))

    def read_outside(self, op, ctx, args):
        # As read(), but the unit is closed before the engine is asked.
        receipted = op == "google_gmail_receipt_get"
        with self.runtime.database.read() as uow:
            self.access(ctx, uow)
            if op == "google_gmail_capabilities_get" and (listed := self.accounts(args)) is not None:
                return self.checked(listed)
            client = self.receipt_client(args, uow) if receipted else self.client(args.get("account_id"))
            if receipted:
                job = self.job_state(uow, args["request_id"])
                row = mail_job(uow, PROGRAM, args["request_id"])
        if receipted:
            return self.checked(self.receipt_outside(client, args["request_id"], job, row))
        return self.checked(self.fetch(op, ctx, args, client))

    def fetch(self, op, ctx, args, client):
        kind = op.removeprefix("google_gmail_")
        if kind == "capabilities_get":
            return self.account(client)
        if kind == "identities_list":
            return client.identities()
        if kind == "folders_list":
            return client.folders()
        if kind == "messages_search":
            return client.search({key: value for key, value in args.items() if key != "account_id"})
        if kind == "message_get":
            return readable(client.message(args["message_id"]), args.get("body_format", "text"))
        if kind == "thread_get":
            found = client.thread(args["thread_id"], position=args.get("position"), limit=args.get("limit"))
            return readable(found, args.get("body_format", "text"))
        return self.attachment(client, args)

    @staticmethod
    def checked(result):
        if not isinstance(result, dict) or len(json.dumps(plain(result), default=str)) > MAX_RESULT_BYTES:
            raise DomainError(INVALID_RESULT, "The email engine returned an invalid or oversized result")
        return plain(result)

    def receipt_client(self, args, uow):
        # A job keeps its account also after that account was disconnected.
        account = None
        if args.get("account_id") is None and self.gmail.connections():
            account = self.job_account(uow, args["request_id"])
        return self.gmail.at(account) if account is not None else self.client(args.get("account_id"))

    @staticmethod
    def job_account(uow, request_id):
        row = _job_row(uow, "arguments_json", request_id)
        return None if row is None else (_decoded(row["arguments_json"]) or {}).get("account_id")

    @staticmethod
    def job_state(uow, request_id):
        row = _job_row(uow, "state, attempts, error_json, definition_ref_json, created_at, updated_at", request_id)
        if row is None:
            return None
        error, ref = _decoded(row["error_json"]), _decoded(row["definition_ref_json"])
        return {"state": row["state"], "attempts": row["attempts"], "operation": (ref or {}).get("gmail_operation"),
                "error_code": error.get("code") if isinstance(error, dict) else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def receipt(self, client, request_id, uow):
        return self.receipt_result(self.job_state(uow, request_id), mail_job(uow, PROGRAM, request_id), request_id, client)

    def receipt_outside(self, client, request_id, job, row):
        return self.receipt_result(job, row, request_id, client)

    @staticmethod
    def receipt_result(job, row, request_id, client):
        try:
            receipt = client.receipt(request_id)
        except DomainError as error:
            if job is None or error.code not in {"operation_unavailable", "google_account_mismatch"}:
                raise
            receipt = None  # the engine cannot be asked now; the job's state is still worth reporting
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
            raise DomainError(INVALID_RESULT, "The email engine returned an invalid attachment chunk")
        content = chunk["content"]
        headers = {str(key).lower(): value for key, value in (chunk.get("headers") or {}).items()}
        try:
            total, offset = int(headers["x-attachment-total"]), int(headers["x-attachment-offset"])
        except (KeyError, TypeError, ValueError):
            raise DomainError(INVALID_RESULT, "The email engine returned incomplete attachment range metadata") from None
        if total < 0 or offset < 0 or offset > total or offset + len(content) > total:
            raise DomainError(INVALID_RESULT, "The email engine returned invalid attachment range metadata")
        return {"message_id": args["message_id"], "attachment_id": args["attachment_id"], "total": total, "offset": offset,
                "next_offset": offset + len(content), "content_base64": base64.b64encode(content).decode()}

    def require_worker(self, uow) -> None:
        authority = getattr(self.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", NO_WORKER)
        try:
            authority.require_worker(authority.worker_id(PROGRAM, uow), None, uow)
        except DomainError:
            raise DomainError("operation_unavailable", NO_WORKER) from None

    def builder(self, op, ctx, args, options, uow, files=None, account=None):
        """``files`` and ``account`` are what an earlier proposal of this mail fixed; without ``files`` they are copied now."""
        name, op = op, canonical(op)  # a plan keeps the name it was made under
        sends = op in SENDING
        self.access(ctx, uow)
        if sends and ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Ask an authorized agent to propose the email, then approve its Signoff")
        if args.get("reply_message_id") and args.get("forward_message_id"):
            raise DomainError("validation_error", "A compose action cannot be both a reply and a forward")
        check_addresses(args)
        if sends and ("\x00" in args["body"] or not args["body"].strip() or not args["subject"].strip()
                      or any(c in args["subject"] for c in "\r\n\x00")):
            raise DomainError("validation_error", "Email requires a single-line subject and a nonempty body")
        client = self.client(account or args.get("account_id"), args.get("from_address"))
        self.require_worker(uow)
        capabilities = self.account_view(client, uow)
        account_id = capabilities["account_id"]  # pinned in the job, never added to the arguments
        args = plain(args)
        advertised = capabilities.get("actions")
        action = ACTIONS[op]
        if not isinstance(advertised, list) or action not in advertised:
            raise DomainError("operation_unavailable", "The connected Gmail account does not advertise the requested capability")
        if op in COMPOSING:
            check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        source = forward_source(client, args["forward_message_id"]) if op == "google_gmail_forward" else None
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
        shown = {"account_id": account_id, **{key: value for key, value in args.items()
                                              if key != "attachments" and (sends or key != "body")}}
        if "attachments" in args:
            shown["attachments"] = files
        job = {"scope": "global", "account_id": account_id, "operation": job_operation(name), "arguments": args}
        warning = unconfirmed_send_fields(uow, PROGRAM, job) if sends else ()
        builder.previews.append(StructuredPreview(label, (*warning, *(FieldChange(k, None, v) for k, v in shown.items()))))
        if source is not None:
            job["source_digest"] = canonical_hash(source)
            sender = (source.get("from") or {}).get("emailAddress", {}).get("address", "")
            names = ", ".join(item.get("name", "attachment") for item in source["attachments"]) or "None"
            builder.effects.extend([
                f"Source body:\nFrom: {sender}\nSubject: {source.get('subject') or ''}\n\n" + source["body"]["content"],
                "Source attachments: " + names])
        shown_lengths = len(builder.resources), len(builder.previews), len(builder.effects)
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"gmail_operation": job_operation(name), **({"mail_files": files} if files else {})})
        if sends:
            # The queued job stays in the plan but is not shown as a second email preview.
            del builder.resources[shown_lengths[0]:], builder.previews[shown_lengths[1]:], builder.effects[shown_lengths[2]:]
        builder.effects.append("Approving queues this email for sending. Saving edits does not send it." if sends else
            "The email engine receives one named, idempotent account action after current authorization is rechecked; an uncertain outcome is recovered from its receipt, never by sending again.")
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
        if op not in SENDING:
            return
        args = plain(plan.arguments)
        refuse_inline(args)
        self.runtime.registry.bind_arguments(op, args)
        jobs = [change for change in plan.changes if change.resource.resource_type == "jobs"]
        if len(jobs) != 1:
            raise DomainError("invalid_plan", MISMATCH)
        account_id = (plain(jobs[0].values.get("arguments_json")) or {}).get("account_id")
        if not isinstance(account_id, str) or args.get("account_id", account_id) != account_id:
            raise DomainError("invalid_plan", "Email plan names no account")
        client = self.client(account_id)
        capabilities = self.account_view(client, uow)
        check_sender(capabilities.get("identities") or [], args["identity_id"], args["from_address"])
        expected = {"scope": "global", "account_id": account_id, "operation": job_operation(op), "arguments": args}
        if op == "google_gmail_forward":
            expected["source_digest"] = canonical_hash(forward_source(client, args["forward_message_id"]))
        if plain(jobs[0].values.get("arguments_json")) != expected:
            raise DomainError("invalid_plan", MISMATCH)
        if args.get("attachments"):
            self.outbox.verify(job_files(plain(jobs[0].values), args))

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        args = {**plain(original.arguments), **changes}
        self.runtime.registry.bind_arguments(canonical(original.operation_name), args)
        job = _job_change(original)
        files = job_files(plain(job.values), args)
        return self.builder(original.operation_name, ctx, args, None, uow, files=files,
                            account=plain(job.values)["arguments_json"]["account_id"]).build()

    @staticmethod
    def apply(ctx, plan, uow):
        apply_records(ctx, plan, uow)
        job_id = _job_change(plan).resource.resource_id
        return {"job_id": job_id, **({"state": "queued"} if canonical(plan.operation_name) in COMPOSING else {})}
