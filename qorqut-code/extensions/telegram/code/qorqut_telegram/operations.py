from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, new_id, plain
from . import notify as urgent, store
from .bridge import TelegramBridge
from .config import AGENT_CHATS
from .media_operations import TelegramFiles
from .outbox import enqueue_text

UUID = {"type": "string", "format": "uuid"}
SECRET_SECONDS, REQUEST_SECONDS = 600, 3600
HISTORY_LIMIT = 10
COMMON = {"supports_signoff": False, "scope_kinds": frozenset({"global"}), "global_capability": "read_global_context",
          "resolve_namespace": lambda ctx, args: "global"}
# The host's instruction index names this file as the source of these texts.
SEND_SCHEMA = schema({
    "text": {"type": "string", "minLength": 1, "maxLength": store.MAX_UNICODE_CHARS,
             "description": instruction_text('operations-plain-text-at-most-4000-characters-no-formatting')},
    "purpose": {"enum": ["reply", "blocking_input", "update"]},
    "reply_to": {**UUID, "description": instruction_text('media-operations-optional-local-message-id-from-telegram-history')},
    "request_key": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$", "maxLength": 80},
    "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    "input_mode": {"enum": ["text", "secret", "screen_action"]},
    "expires_in_seconds": {"type": "integer", "minimum": 60, "maximum": 3600},
}, ("text", "purpose"))
RESOLVE_SCHEMA = schema({
    "outbox_id": UUID, "action": {"enum": ["mark_delivered", "retry"]}, "provider_message_id": {"type": "integer", "minimum": 1},
    "expected_revision": {"type": "integer", "minimum": 1,
                          "description": instruction_text('operations-the-receipt-revision-you-inspected')},
}, ("outbox_id", "action", "expected_revision"))
REQUEST_GUIDANCE = {
    "text": instruction_text('operations-reply-to-this-message-with-your-answer'),
    "secret": instruction_text('operations-reply-to-this-message-with-the-requested-code'),
    "screen_action": instruction_text('operations-do-the-action-on-the-screen-then-reply'),
}


def render_request(text, request, expires_at):
    expiry = store.parse(expires_at).strftime("%Y-%m-%d %H:%M UTC")
    return (f"{text.strip()}\n\nWhy it is needed: {request['reason'].strip()}\nExpires: {expiry}\n"
            f"{REQUEST_GUIDANCE[request['input_mode']]}")


def _sender(row):
    return "owner" if row["direction"] == "inbound" else "you"


def _request(row, **more):
    return {"request_key": row["request_key"], "input_mode": row["input_mode"], "state": row["request_state"], **more}


def _pending(uow, chat, condition, *args):
    return store.query(uow, "SELECT * FROM telegram_messages WHERE chat_name=? AND chat_id=? AND message_thread_id IS ? "
                       "AND request_state='pending' AND " + condition, chat.name, *chat.destination, *args)


class TelegramOperations:
    def __init__(self, runtime, bridge: TelegramBridge):
        self.runtime, self.bridge, self.app = runtime, bridge, runtime.application

    def register(self):
        def add(name, arguments, exposure, description, **options):
            self.runtime.registry.register(OperationDescriptor("telegram_" + name, arguments, **COMMON, exposure=frozenset(exposure),
                                                               description=description, **options))
        add("send", SEND_SCHEMA, {"mcp"}, instruction_text('operations-send-a-plain-text-message-to-the-owner'),
            prepare=self.prepare_send, apply=self.apply_send)
        add("history", schema({"limit": {"type": "integer", "minimum": 1, "maximum": HISTORY_LIMIT}}), {"mcp"},
            instruction_text('operations-read-the-last-messages-default-and-maximum-10'), effect_kind="read", read=self.history)
        add("delivery_get", schema({"message_id": UUID, "outbox_id": UUID}), {"mcp", "dashboard"},
            instruction_text('operations-read-delivery-receipts-one-message-by-its-local'), effect_kind="read", read=self.delivery_get)
        add("notify", schema(urgent.INPUT_SCHEMA, urgent.REQUIRED), {"dashboard", "worker"},
            instruction_text('operations-post-or-update-one-actionable-notification-in-urgent'),
            prepare=self.prepare_notify, apply=self.apply_notify)
        add("status", schema(), {"dashboard"}, instruction_text('operations-owner-status-of-the-telegram-bridge-health-cursor'),
            owner_only=True, effect_kind="read", read=self.status)
        add("delivery_resolve", RESOLVE_SCHEMA, {"dashboard"},
            instruction_text('operations-resolve-one-uncertain-telegram-send-or-edit-named'),
            owner_only=True, prepare=self.prepare_resolve, apply=self.apply_resolve)
        self.bridge.admit_hooks |= {"agent": self.admit_agent, "notify": self.admit_notify}
        self.files = TelegramFiles(self).register(COMMON)
        self.app.telegram_operations = self
        return self

    def plan(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.bridge.clock, namespace="global", affected_scope={"kind": "global"}).build()

    def _require_enabled(self):
        if not self.bridge.config.enabled:
            raise DomainError("operation_unavailable", "The Telegram bridge is not enabled")

    def agent_chat(self, ctx, uow):
        """``(current context, chat)`` of the one agent that has a chat, or a refusal."""
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Telegram tools are limited to the configured Global agents themselves")
        self._require_enabled()
        chat = self.bridge.config.agent_chat(ctx.principal_id)
        if chat is None or chat.name not in AGENT_CHATS:
            raise DomainError("forbidden", "This agent has no Telegram chat")
        self.bridge.check_binding(uow)
        try:
            self.bridge.check_agent_chat(uow, chat)
        except DomainError as exc:
            raise DomainError("forbidden", exc.message) from None
        return ctx, chat

    def validate_send(self, ctx, args, uow):
        """``(ctx, chat, request or None, the message replied to or None)``."""
        ctx, chat = self.agent_chat(ctx, uow)
        text, request, reply = args["text"], None, None
        if not text.strip():
            raise DomainError("validation_error", "A Telegram message needs text")
        if not store.fits(text):
            raise DomainError("validation_error", "Telegram text exceeds 4000 characters or 4096 UTF-16 units")
        needed = ("request_key", "reason", "input_mode")
        if args["purpose"] == "blocking_input":
            missing = [name for name in needed if name not in args]
            if missing:
                raise DomainError("validation_error", "blocking_input requires " + ", ".join(missing))
            request = {name: args[name] for name in needed}
            secret = request["input_mode"] == "secret"
            request["lifetime"] = args.get("expires_in_seconds", SECRET_SECONDS if secret else REQUEST_SECONDS)
            if secret and request["lifetime"] > SECRET_SECONDS:
                raise DomainError("validation_error", "A secret request expires within 10 minutes")
            # Every expiry is shown in the same width, so any time measures the final text.
            if not store.fits(render_request(text, request, "2000-01-01T00:00:00Z")):
                raise DomainError("validation_error", "The request with its reason and instructions exceeds 4000 characters; shorten it")
        elif any(name in args for name in (*needed, "expires_in_seconds")):
            raise DomainError("validation_error", "Request fields are only valid with purpose blocking_input")
        if "reply_to" in args:
            reply = store.message(uow, args["reply_to"])
            if not store.in_destination(reply, chat):
                raise DomainError("not_found", "The reply target is unavailable in your chat")
        return ctx, chat, request, reply

    def prepare_send(self, ctx, args, options, uow):
        return self.plan(self.validate_send(ctx, args, uow)[0], "telegram_send", args, "Send Telegram message")

    def apply_send(self, ctx, plan, uow):
        args, now = plain(plan.arguments), self.bridge.now()
        ctx, chat, request, reply = self.validate_send(ctx, args, uow)
        text = args["text"]
        if request:
            self.expire_stale(uow, chat, now)
            asked = store.pending_request(uow, chat, request["request_key"])
            if asked:
                same = {"body": render_request(text, request, asked["request_expires_at"]), "request_reason": request["reason"],
                        "input_mode": request["input_mode"]}
                if any(asked[key] != value for key, value in same.items()):
                    raise DomainError("revision_conflict", "A pending request with this key differs; use a new request_key or wait for it to end")
                return self.view(uow, asked, reused=True)
            if request["input_mode"] == "secret" and _pending(uow, chat, "input_mode='secret'"):
                raise DomainError("revision_conflict", "One secret request may be outstanding in a chat")
            request["expires_at"] = store.plus(now, request["lifetime"])
            text = render_request(text, request, request["expires_at"])
        store.refuse_uncertain_repeat(uow, chat, body=text, reply_to_id=reply and reply["id"])
        message = enqueue_text(self.bridge, uow, chat, text=text, purpose=args["purpose"], source_kind="agent", source_key=new_id(),
                               agent_id=ctx.principal_id, reply_to=reply, request=request)[0]
        self.bridge.wake()
        return self.view(uow, message)

    @staticmethod
    def expire_stale(uow, chat, now):
        """A request that ended before the periodic sweep saw it must not block a new one."""
        for row in _pending(uow, chat, "request_expires_at<=?", now):
            store.close_request(uow, row, "expired", row["request_expires_at"])
            if row["input_mode"] == "secret":
                store.enqueue_cleanup(uow, row["id"], "secret_request_expired", now=now)

    def view(self, uow, message, *, reused=False, owner=False):
        outbox = store.outbox(uow, message["outbox_id"]) if message["outbox_id"] else None
        sent = message["direction"] == "outbound"
        result = {"message_id": message["id"], "purpose": message["purpose"], "from": _sender(message),
                  "state": outbox["state"] if outbox else "queued" if sent else "received", "created_at": message["created_at"]}
        if outbox:
            result |= {key: outbox[key] for key in ("attempts", "error_code", "sent_at")}
        attachment = store.attachment_of(uow, message["id"]) if sent else None
        if attachment:
            result["attachment"] = attachment
            if message["reply_to_id"]:
                result["reply_to"] = message["reply_to_id"]
        if message["request_key"]:
            result["request"] = _request(message, expires_at=message["request_expires_at"])
        if reused:
            result["reused"] = True
        if owner:
            receipt = outbox or {}
            rows = store.query(uow, "SELECT * FROM telegram_outbox WHERE message_id=? ORDER BY created_at, rowid", message["id"])
            result |= {"chat": message["chat_name"], **{key: message[key] for key in ("message_thread_id", "agent_id", "outbox_id")},
                       "receipt_revision": receipt.get("revision"), "error_message": receipt.get("error_message"),
                       "provider_message_id": receipt.get("provider_message_id") or message["telegram_message_id"],
                       "deliveries": [{"outbox_id": row["id"], "receipt_revision": row["revision"], **{key: row[key] for key in (
                           "kind", "state", "event_sequence", "error_code", "provider_message_id", "created_at")}} for row in rows]}
        return result

    def history(self, ctx, args, options, uow):
        ctx, chat = self.agent_chat(ctx, uow)
        state, items = store.get_state(uow), []
        activation = state["activation_at"] if state else self.bridge.config.activation_at
        for row in store.history(uow, chat, ctx.principal_id, activation_at=activation, limit=args.get("limit", HISTORY_LIMIT)):
            attachment = store.attachment_view(row) if row["sha256"] else None
            hidden = row["body_redacted"] or row["body"] is None
            item = {"message_id": row["id"], "from": _sender(row), "purpose": row["purpose"], "at": row["occurred_at"],
                    "text": store.REDACTED_BODY if hidden else store.display_text(row["body"], attachment), "reply_to": row["reply_to_id"]}
            if attachment:
                item["attachment"] = attachment
            if row["direction"] == "outbound":
                item["delivery_state"] = row["delivery_state"]
            if row["request_key"]:
                item["request"] = _request(row)
            items.append(item)
        return {"items": items}

    def delivery_get(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        owner, by_outbox = ctx.principal_kind == "human", "outbox_id" in args
        if not owner:
            ctx, _ = self.agent_chat(ctx, uow)
            if by_outbox:
                raise DomainError("forbidden", "Only the installation owner may read a delivery by its outbox_id")
        elif (uow.repository("installation").get("service") or {}).get("owner_principal_id") != ctx.principal_id:
            raise DomainError("forbidden", "Only the installation owner may read every Telegram receipt")
        if by_outbox and "message_id" in args:
            raise DomainError("validation_error", "Give a message_id or an outbox_id, not both")
        if by_outbox or "message_id" in args:
            message_id = (store.outbox(uow, args["outbox_id"]) or {}).get("message_id") if by_outbox else args["message_id"]
            row = store.message(uow, message_id) if message_id else None
            if not row or row["direction"] != "outbound" or not owner and row["agent_id"] != ctx.principal_id:
                raise DomainError("not_found", "No such Telegram message")
            rows = [row]
        else:
            mine, who = ("", ()) if owner else ("AND agent_id=? ", (ctx.principal_id,))
            rows = store.query(uow, f"SELECT * FROM telegram_messages WHERE direction='outbound' {mine}"
                               "ORDER BY created_at DESC, rowid DESC LIMIT 10", *who)
        return {"items": [self.view(uow, row, owner=owner) for row in rows]}

    def status(self, ctx, args, options, uow):
        return self.bridge.status()

    def notify_producer(self, ctx):
        if ctx.principal_kind == "agent":
            raise DomainError("forbidden", "Agents notify the owner through their own Telegram chat")
        return "owner" if ctx.principal_kind == "human" else f"principal:{ctx.principal_id}"

    def prepare_notify(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        self.notify_producer(ctx)
        self._require_enabled()
        urgent.render(*urgent.validate(args))
        return self.plan(ctx, "telegram_notify", args, "Post urgent Telegram notification")

    def apply_notify(self, ctx, plan, uow):
        producer = self.notify_producer(self.app.current_context(ctx, uow))
        return urgent.notify(self.bridge, uow, producer, plain(plan.arguments), gateway_producer=None if producer == "owner" else producer)

    def prepare_resolve(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        self.resolvable(args, uow)
        return self.plan(ctx, "telegram_delivery_resolve", args, "Resolve a Telegram delivery")

    @staticmethod
    def resolvable(args, uow):
        """``(message, outbox)`` of an uncertain send or edit at the revision that the owner inspected."""
        outbox = store.outbox(uow, args["outbox_id"])
        message = store.message(uow, outbox["message_id"]) if outbox and outbox["message_id"] else None
        if message is None or message["direction"] != "outbound":
            raise DomainError("not_found", "No such Telegram send")
        if outbox["revision"] != args["expected_revision"]:
            raise DomainError("revision_conflict", "The delivery receipt changed since you inspected it; read it again")
        delivered, provider_id = args["action"] == "mark_delivered", args.get("provider_message_id")
        if outbox["state"] != "uncertain":
            raise DomainError("invalid_transition", f"Only an uncertain send can be {'marked delivered' if delivered else 'retried'}")
        if delivered and provider_id is None:
            raise DomainError("validation_error", "mark_delivered needs the exact Telegram message ID")
        if delivered and outbox["kind"] == "edit" and provider_id != message["telegram_message_id"]:
            raise DomainError("validation_error", "For an edit, give the Telegram message ID of the message that was edited")
        if not delivered and provider_id is not None:
            raise DomainError("validation_error", "retry takes no provider message ID")
        return message, outbox

    def apply_resolve(self, ctx, plan, uow):
        ctx, args = self.app.current_context(ctx, uow), plain(plan.arguments)
        message, outbox = self.resolvable(args, uow)
        bridge, now, edit = self.bridge, self.bridge.now(), outbox["kind"] == "edit"
        settled = {"resolved_by": ctx.principal_id, "resolved_at": now, "error_message": None}
        if args["action"] == "retry":
            # The frozen target and binding stay: the next admission judges them.
            store.set_outbox(uow, outbox, state="queued", attempts=0, next_attempt_at=now, error_code=None, **settled)
            store.requeue_cleanup(uow, outbox, now=now)
            bridge.wake()
        else:
            provider_id = args["provider_message_id"]
            known = store.message_by_provider(uow, outbox["chat_id"], provider_id)
            if known and known["id"] != message["id"] and not edit:
                raise DomainError("validation_error", "That Telegram message ID already belongs to another known message")
            receipt = store.set_outbox(uow, outbox, state="sent", provider_message_id=provider_id, sent_at=now,
                                       error_code="owner_confirmed", **settled)
            if not edit and message["telegram_message_id"] is None:
                store.update_message(uow, message, telegram_message_id=provider_id)
            elif edit and "text" in outbox["payload_json"] and not self._newer_edit(uow, outbox):
                store.update_message(uow, message, body=outbox["payload_json"]["text"])
            hook = bridge.sent_hooks.get(outbox["source_kind"])
            if hook:
                hook(uow, receipt, provider_id)
            if store.requeue_cleanup(uow, outbox, now=now) is not None:
                bridge.wake()
        return self.view(uow, store.message(uow, message["id"]), owner=True)

    @staticmethod
    def _newer_edit(uow, outbox):
        """Whether a later edit already reached Telegram, whose text then stays."""
        order = "created_at" if outbox["event_sequence"] is None else "event_sequence"
        return store.first(uow, f"SELECT 1 FROM telegram_outbox WHERE message_id=? AND kind='edit' AND state='sent' AND {order}>? AND id!=?",
                           outbox["message_id"], outbox[order], outbox["id"])

    def _require_grant(self, uow, principal_id, operation, refusal):
        policy = self.app.policy
        context = policy.context_for(principal_id, project_id=None, review_project_id=None, uow=uow)
        if policy.resolve(context, self.runtime.registry.get(operation), (), uow).mode != "allow":
            raise DomainError("policy_denied", refusal)

    def grant_lost(self, uow, row, operation, refusal):
        """The verdict that cancels a send whose agent lost its chat or its grant, else None."""
        try:
            chat = self.bridge.config.agent_chat(row["agent_id"])
            if chat is None or chat.name not in AGENT_CHATS or not store.in_destination(row, chat):
                raise DomainError("forbidden", "The agent is no longer bound to this chat and topic")
            self.bridge.check_agent_chat(uow, chat)
            self._require_grant(uow, row["agent_id"], operation, refusal)
        except DomainError as exc:
            return "cancelled", "grant_revoked", exc.message

    def admit_agent(self, uow, row):
        return self.grant_lost(uow, row, "telegram_send", "The Telegram grant was revoked")

    def admit_notify(self, uow, row):
        producer = row["producer_id"] or ""
        if producer.startswith("principal:"):
            try:
                self._require_grant(uow, producer.removeprefix("principal:"), "telegram_notify", "The notification grant was revoked")
            except DomainError as exc:
                return "cancelled", "grant_revoked", exc.message
        return urgent.admit(uow, row)
