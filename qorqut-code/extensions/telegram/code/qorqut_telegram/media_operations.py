from contextlib import contextmanager
from dataclasses import replace

from qorqut.outbound_files.sources import EXPECTED_SHA256_SCHEMA, SOURCE_SCHEMA, FileSources, complete_document_source
from qorqut.outbound_files.validation import validate_sha256
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, canonical_hash, plain
from . import store
from .media_schema import OPERATION_NAME, SEND_AS
from .media_validation import CAPTION_LIMIT, validate_caption, validate_snapshot
from .outbox import AuthorityMoved, enqueue_file

PREPARED = "telegram_file_prepared"
# The first four are also columns of a message; a queued entry has all of them.
DESTINATION = ("chat_name", "chat_id", "message_thread_id", "agent_id", "config_generation", "binding_fingerprint")
# The host's instruction index names this file as the source of these texts.
ARGUMENTS = schema({
    "source": SOURCE_SCHEMA,
    "expected_sha256": EXPECTED_SHA256_SCHEMA,
    "send_as": {"enum": list(SEND_AS), "description": instruction_text('media-operations-document-keeps-any-file-up-to-50')},
    "purpose": {"enum": ["reply", "update"],
                "description": instruction_text('media-operations-reply-answers-the-owner-update-reports-progress')},
    "caption": {"type": "string", "maxLength": CAPTION_LIMIT,
                "description": instruction_text('media-operations-optional-plain-text-caption-at-most-1024')},
    "reply_to": {"type": "string", "format": "uuid",
                 "description": instruction_text('media-operations-optional-local-message-id-from-telegram-history')},
}, ("source", "expected_sha256", "send_as", "purpose"))
DESCRIPTION = instruction_text('media-operations-send-one-file-or-photo-to-the')
REPLY_CHANGED = "The message to reply to is no longer the one this file was prepared for"
KEY_REUSED = "This idempotency key was already used for a different file request"


def _damaged(message="The saved file request is damaged"):
    return DomainError("payload_mismatch", message)


def _closed(value, *keys):
    return isinstance(value, dict) and set(value) == set(keys)


def _versioned(value, *keys):
    return _closed(value, "version", *keys) and type(value["version"]) is int and value["version"] == 1


def parse_manifest(value):
    value = plain(value)
    if not (_versioned(value, "source", "destination", "caption", "reply") and isinstance(value["source"], dict)
            and isinstance(value["caption"], str) and _closed(value["destination"], *DESTINATION)):
        raise _damaged()
    reply = value["reply"]
    if reply is not None and not (_closed(reply, "message_id", "provider_message_id") and isinstance(reply["message_id"], str)
                                  and type(reply["provider_message_id"]) is int and reply["provider_message_id"] > 0):
        raise _damaged()
    return value


def _same_place(row, destination):
    return all(row[key] == destination[key] for key in DESTINATION[:4])


def _reply_intact(uow, manifest):
    reply = manifest["reply"]
    row = reply and store.message(uow, reply["message_id"])
    return reply is None or bool(row) and _same_place(row, manifest["destination"]) and (
        row["telegram_message_id"] == reply["provider_message_id"])


class TelegramFiles:
    def __init__(self, operations):
        self.operations, self.runtime, self.app = operations, operations.runtime, operations.app
        self.sources = FileSources(self.runtime)

    @property
    def bridge(self):
        return self.operations.bridge

    @property
    def media(self):
        return self.bridge.media

    def register(self, common):
        self.runtime.registry.register(OperationDescriptor(
            OPERATION_NAME, ARGUMENTS, **common, exposure=frozenset({"mcp"}), description=DESCRIPTION, prepare=self.prepare,
            external=self.external, apply=self.apply, replay_validator=self.replay_validator, complete_references=complete_document_source))
        self.bridge.admit_hooks[store.AGENT_FILE_SOURCE] = self.admit
        self.bridge.media_loaders[store.AGENT_FILE_SOURCE] = self.load
        return self

    def _caller(self, ctx, uow):
        """``(ctx, chat, the destination as a manifest freezes it)``."""
        ctx, chat = self.operations.agent_chat(ctx, uow)
        binding = self.bridge.check_binding(uow)
        return ctx, chat, dict(zip(DESTINATION, (chat.name, *chat.destination, ctx.principal_id, binding["generation"], binding["fingerprint"])))

    @staticmethod
    def _reply(uow, reply_to, destination):
        if reply_to is None:
            return None
        row = store.message(uow, reply_to)
        if row is None or not _same_place(row, destination):
            raise DomainError("not_found", "The reply target is unavailable in your chat")
        provider_id = row["telegram_message_id"]
        if type(provider_id) is not int or provider_id < 1:
            raise DomainError("validation_error", "The message you reply to has no Telegram message yet", details={"field": "reply_to"})
        return {"message_id": row["id"], "provider_message_id": provider_id}

    def _check_frozen(self, ctx, destination, manifest, uow):
        """The source, authorized again to the same facts without being read."""
        if manifest["destination"] != destination:
            raise DomainError("binding_changed", "The Telegram destination or binding changed after this file was frozen; "
                              "use a new idempotency key")
        source = self.sources.recheck(ctx, manifest["source"], uow)
        if not _reply_intact(uow, manifest):
            raise DomainError("reply_changed", REPLY_CHANGED)
        return source

    def prepare(self, ctx, args, options, uow):
        """A key that was used before gets the facts it froze: nothing is derived again."""
        args = plain(args)
        ctx, _, destination = self._caller(ctx, uow)
        digest, caption = canonical_hash(args), validate_caption(args.get("caption", ""))
        validate_sha256(args["expected_sha256"])
        saved = self.media.find(uow, ctx.principal_id, options.idempotency_key)
        if saved is None:
            source = self.sources.authorize(ctx, args["source"], uow)
            filename = source.filename
            manifest = {"version": 1, "source": source.binding, "destination": destination, "caption": caption,
                        "reply": self._reply(uow, args.get("reply_to"), destination)}
        elif saved["arguments_hash"] != digest:
            raise DomainError("idempotency_conflict", KEY_REUSED)
        else:
            manifest, filename = parse_manifest(saved["source_binding"]), saved["filename"]
            self._check_frozen(ctx, destination, manifest, uow)
        plan = self.operations.plan(ctx, OPERATION_NAME, args, "Send Telegram file")
        # The preview carries the frozen facts to the later phases; it is never returned.
        return replace(plan, preview={**plain(plan.preview), PREPARED: {
            "key": options.idempotency_key, "arguments_hash": digest, "manifest": manifest, "filename": filename}})

    @staticmethod
    def _prepared(ctx, plan):
        preview = plain(plan.preview)
        prepared = preview.get(PREPARED) if isinstance(preview, dict) else None
        if not (plan.operation_name == OPERATION_NAME and plan.principal_id == ctx.principal_id
                and _closed(prepared, "key", "arguments_hash", "manifest", "filename") and isinstance(prepared["key"], str)
                and prepared["arguments_hash"] == canonical_hash(plan.arguments) and isinstance(prepared["filename"], str)):
            raise DomainError("invalid_plan", "The file request was not prepared by this operation")
        manifest = parse_manifest(prepared["manifest"])
        if not manifest["source"].get("principal_id") == manifest["destination"]["agent_id"] == ctx.principal_id:
            raise DomainError("invalid_plan", "The file request was prepared for another agent")
        return {**prepared, "manifest": manifest}

    @contextmanager
    def _open(self, source):
        with self.sources.open_source(source) as opened:
            yield opened.stream
            opened.assert_unchanged()

    def external(self, ctx, plan):
        prepared, args = self._prepared(ctx, plan), plain(plan.arguments)
        key, filename, manifest = prepared["key"], prepared["filename"], prepared["manifest"]
        with self.bridge.read() as uow:
            ctx, _, destination = self._caller(ctx, uow)
            source = self._check_frozen(ctx, destination, manifest, uow)
            known = self.media.find(uow, ctx.principal_id, key) is not None
        if not known and source.filename != filename:
            raise DomainError("source_changed", "The source no longer has the file name it was prepared with")
        self.media.stage(principal_id=ctx.principal_id, request_key=key, arguments_hash=prepared["arguments_hash"], source_binding=manifest,
                         expected_sha256=args["expected_sha256"], filename=filename, send_as=args["send_as"],
                         opener=lambda: self._open(source), validate_snapshot=validate_snapshot, source_kind=source.kind,
                         existing_request=known)

    def apply(self, ctx, plan, uow):
        prepared, args = self._prepared(ctx, plan), plain(plan.arguments)
        ctx, chat, destination = self._caller(ctx, uow)
        payload = self.media.find(uow, ctx.principal_id, prepared["key"])
        if payload is None or payload["state"] not in ("ready", "attached"):
            raise DomainError("payload_unavailable", "The file for this request is not sealed; use a new idempotency key")
        manifest = parse_manifest(payload["source_binding"])
        if (manifest != prepared["manifest"] or any(payload[key] != prepared[key] for key in ("arguments_hash", "filename"))
                or any(payload[key] != args[key] for key in ("send_as", "expected_sha256"))):
            raise DomainError("idempotency_conflict", KEY_REUSED)
        self._check_frozen(ctx, destination, manifest, uow)
        if payload["state"] == "attached":
            return self.operations.view(uow, store.message(uow, payload["message_id"]), reused=True)
        caption, reply = manifest["caption"], manifest["reply"]
        store.refuse_uncertain_repeat(uow, chat, body=caption, sha256=payload["sha256"])
        message, outbox, _ = enqueue_file(
            self.bridge, uow, chat, caption=caption, purpose=args["purpose"], send_as=args["send_as"], payload_id=payload["payload_id"],
            agent_id=ctx.principal_id, reply_to=reply and store.message(uow, reply["message_id"]))
        self.media.attach(uow, payload["payload_id"], message_id=message["id"], outbox_id=outbox["id"])
        self.bridge.wake()
        return self.operations.view(uow, store.message(uow, message["id"]))

    def replay_validator(self, ctx, args, replay, uow):
        """A saved receipt goes only to the agent that sent the file, while it may still read the source."""
        data = plain(replay.data)
        message_id = data.get("message_id") if isinstance(data, dict) else None
        ctx, *_ = self._caller(ctx, uow)
        payload = self.media.for_message(uow, message_id) if isinstance(message_id, str) else None
        if payload is None or payload["principal_id"] != ctx.principal_id:
            raise DomainError("forbidden", "This receipt does not belong to your Telegram file requests")
        self.sources.recheck(ctx, parse_manifest(payload["source_binding"])["source"], uow)

    def _payload(self, uow, payload_id):
        try:
            return self.media.inspect(uow, payload_id)
        except DomainError:
            raise DomainError("payload_missing", "The attachment record is missing") from None

    def _manifest(self, uow, row):
        """Of a queued entry, whose payload and message must agree with it."""
        envelope = row["payload_json"]
        if not _versioned(envelope, "payload_id") or not isinstance(envelope["payload_id"], str):
            raise _damaged("The queued attachment is not a version 1 payload reference")
        payload = self._payload(uow, envelope["payload_id"])
        if payload["state"] != "attached":
            raise DomainError("payload_unavailable", f"The attachment snapshot is {payload['state']}")
        if any(payload[mine] != row[its] for mine, its in (("message_id", "message_id"), ("outbox_id", "id"), ("principal_id", "agent_id"),
                                                           ("send_as", "kind"))):
            raise _damaged("The delivery does not match its attachment record")
        manifest = parse_manifest(payload["source_binding"])
        message, reply = store.message(uow, row["message_id"]) if row["message_id"] else None, manifest["reply"]
        answered = (reply["message_id"], reply["provider_message_id"]) if reply else (None, None)
        if (message is None or message["direction"] != "outbound" or not _same_place(message, row) or message["body"] != manifest["caption"]
                or any(row[key] != value for key, value in manifest["destination"].items())
                or (message["reply_to_id"], message["reply_to_telegram_id"]) != answered):
            raise _damaged("The delivery does not match its frozen file request")
        return manifest

    def _verdict(self, uow, row):
        """None when the file may be sent now, else ``(state, code, message)``; ``deferred`` is a passing refusal of the source."""
        lost = self.operations.grant_lost(uow, row, OPERATION_NAME, "The Telegram file grant was revoked")
        if lost:
            return lost
        try:
            manifest = self._manifest(uow, row)
        except DomainError as exc:
            return "failed", exc.code, exc.message
        # Resolving the agent's context makes it the acting principal of the unit, which is the caller's.
        actor = getattr(uow, "actor_id", None)
        try:
            ctx = self.app.current_context(InvocationContext(Principal(row["agent_id"], "agent")), uow)
            self.sources.recheck(ctx, manifest["source"], uow)
        except DomainError as exc:
            return "deferred" if exc.retryable else "cancelled", "source_revoked", exc.message
        finally:
            uow.actor_id = actor
        return None if _reply_intact(uow, manifest) else ("failed", "reply_changed", REPLY_CHANGED)

    def admit(self, uow, row):
        verdict = self._verdict(uow, row)
        return verdict if verdict and verdict[0] != "deferred" else None

    def _require_binding(self, uow, row):
        """A binding that moved and came back has a new generation, which also ends this send."""
        try:
            now = self.bridge.check_binding(uow)
            if (now["generation"], now["fingerprint"]) != (row["config_generation"], row["binding_fingerprint"]):
                raise DomainError("binding_changed", "The Telegram binding or owner changed after this was accepted")
        except DomainError as exc:
            raise AuthorityMoved(exc.code, exc.message, fail=exc) from None

    def _require(self, uow, row):
        verdict = self._verdict(uow, row)
        if verdict:
            state, code, message = verdict
            raise DomainError(code, message) if state == "failed" else AuthorityMoved(code, message, retry=state == "deferred")

    @contextmanager
    def load(self, envelope):
        """Yields ``(filename, stream, size, caption, content_type)`` of the sealed snapshot. The authority is judged once more after
        the bytes were verified, just before they are handed over."""
        with self.bridge.read() as uow:
            payload = self._payload(uow, envelope["payload_id"])
            row = store.outbox(uow, payload["outbox_id"]) if payload["outbox_id"] else None
            if row is None or row["state"] != "dispatching" or row["payload_json"] != envelope:
                raise _damaged("The delivery does not match its attachment record")
            self._require(uow, row)
            caption = parse_manifest(payload["source_binding"])["caption"]
        with self.media.open_payload(envelope["payload_id"]) as opened:
            with self.bridge.read() as uow:
                row = store.outbox(uow, row["id"])
                if row is None or row["state"] != "dispatching":
                    raise _damaged("The delivery is no longer being dispatched")
                self._require_binding(uow, row)
                self._require(uow, row)
            facts = opened.metadata
            yield facts["filename"], opened.stream, facts["size"], caption, (facts.get("validated") or {}).get("mime")
