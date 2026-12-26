from __future__ import annotations

import json

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import UUID, PlanBuilder, schema, timestamp
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.conversations import SUMMARY, author, normalize_summary
from qorqut_operations.discussion.threads import RELAY, attribution, read_attribution, save_attribution
from qorqut_operations.records.locate import named_record_scope
from qorqut_operations.records.references import _bound
from .events import require_methods

HOST_METHODS = ("owner_directed_target", "validate_recipient", "forward_owner_message")
UNAVAILABLE = "Recipient is unavailable in this scope"


def store_message(uow, *, project_id, sender_id, recipient_id, body, at, identity=None, parent=None, summary=None, deliver=True):
    """Writes a message and its event. ``deliver`` puts it in the inbox of the recipient, who must then be an agent."""
    identity = identity or new_id()
    event = uow.connection.execute(
        "INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) VALUES(?,?,?,?,?,?,?)",
        (project_id, "agent_messages", identity, sender_id, "direct_message", body[:160], at)).lastrowid
    uow.connection.execute(
        "INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,summary,"
        "current_sender_id,current_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (identity, event, project_id, sender_id, recipient_id, parent and parent["id"], parent["thread_id"] if parent else identity, body,
         at, summary, sender_id, recipient_id))
    if deliver:
        uow.connection.execute("INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)", (recipient_id, event))
    return identity


def _project_name(project):
    return project["name"] or project["slug"]


class Messages:
    """Messages between agents, and from the owner. They assign no work and give no authority.

    ``host`` supplies ``owner_directed_target(ctx, identity, uow)``, whether that agent answers only to the owner;
    ``validate_recipient(ctx, recipient, parent, uow)``, which refuses; ``forward_owner_message(uow, *, kind, source_id, sender_id,
    worker_id, body, accepted_at)``; and optionally ``message_limit(ctx, recipient, uow)``, in characters."""

    def __init__(self, inbox, *, host):
        require_methods(host, HOST_METHODS, "Messages need a host adapter with: ")
        self.inbox, self.app, self.host = inbox, inbox.app, host

    def register(self, common):
        scope, number = {"scope": {"enum": ["project", "global"]}}, {"type": "integer", "minimum": 1}
        # The number of an inbox event names the message that it delivered.
        reply = {"anyOf": [UUID, number, {"type": "string", "pattern": "^[1-9][0-9]{0,17}$"}]}
        for name, properties, required, description, handlers in (
                ("agents_message_send", {
                    "to_agent_id": UUID, "reply_to": reply, "summary": SUMMARY,
                    "message": {"type": "string", "minLength": 1, "maxLength": 16000}, "relay": RELAY}, ("message",),
                 "messages-send-a-durable-internal-message-to-a-scoped",
                 {"locate_scope": self.locate_reply, "prepare": self.prepare, "apply": self.apply}),
                ("agents_messages_list", {
                    "thread_id": UUID, "counterpart_id": UUID, "after": {"type": "integer", "minimum": 0},
                    "limit": {**number, "maximum": 100}}, (), "messages-read-your-sent-and-received-message-history-in",
                 {"effect_kind": "read", "read": self.history}),
                ("agents_message_recipients", {"role_id": {"type": "string", "minLength": 1, "maxLength": 100}}, (),
                 "messages-find-active-agents-in-the-selected-scope-or", {"effect_kind": "read", "read": self.recipients})):
            self.app.registry.register(OperationDescriptor(name, schema({**scope, **properties}, required), **common, **handlers,
                                                           description=instruction_text(description)))

    @staticmethod
    def scope_visible(ctx, project):
        return project in ctx.allowed_project_ids if project else "read_global_context" in ctx.global_capabilities

    def visible(self, ctx, row):
        return ctx.principal_id in (row["current_sender_id"], row["current_recipient_id"]) and self.scope_visible(ctx, row["project_id"])

    def reply_target(self, ctx, identity, uow):
        """The message with this id, or the one that this event delivered to the caller."""
        numbered = isinstance(identity, int)
        if isinstance(identity, bool):
            return None
        if numbered or isinstance(identity, str) and identity.isdigit():
            row = uow.connection.execute(
                "SELECT m.* FROM agent_messages m JOIN inbox_events e ON e.id=m.event_id JOIN inbox_deliveries d ON d.event_id=e.id "
                "AND d.agent_id=? WHERE e.id=? AND e.source_type='agent_messages'", (ctx.principal_id, int(identity))).fetchone()
            if row or numbered:
                return row
        return uow.connection.execute("SELECT * FROM agent_messages WHERE id=?", (identity,)).fetchone()

    def locate_reply(self, ctx, args, uow):
        """The ``locate_scope`` of a send: without a selected scope, a reply goes to that of its message."""
        identity = args.get("reply_to")
        row = self.reply_target(ctx, identity, uow) if identity else None
        if row is None or not self.visible(ctx, row):
            return args, None
        project_id, (bound, only) = row["project_id"], _bound(self.app, ctx, uow)
        project = uow.repository("projects").get(project_id) if project_id else None
        if (bound and project_id != only or project_id and (project is None or project["archived_at"] is not None)
                or ctx.project_id not in (None, project_id)):
            return args, None
        return named_record_scope(ctx, args, project_id, "Message", row["id"], _project_name(project) if project else "Global")

    def reply_parent(self, ctx, args, uow):
        """The message to reply to; or why this is sent as a new message instead; and the message that ``reply_to`` names, unless the
        caller may not see it."""
        identity = args.get("reply_to")
        if not identity:
            return None, None, None
        row = self.reply_target(ctx, identity, uow)
        if row is None:
            return None, "the reply target was not found", None
        if not self.visible(ctx, row):
            return None, "the message you replied to is not visible to you", None
        project_id = row["project_id"]
        if project_id == ctx.project_id:
            return row, None, row
        project = uow.repository("projects").get(project_id) if project_id else None
        where = f"project {_project_name(project) if project else project_id}" if project_id else "Global"
        return None, "the message you replied to is in " + where, row

    def reply_sender(self, ctx, row):
        """Whom a new message goes to when it cannot be the reply to ``row``."""
        if row is None:
            return None
        return self.counterpart(row, ctx.principal_id) or (None if row["sender_id"] == ctx.principal_id else row["sender_id"])

    @staticmethod
    def collapsed(row):
        """Whether its two participants have become one principal. It is history then, with no reply and no delivery."""
        return row["current_sender_id"] == row["current_recipient_id"] and row["sender_id"] != row["recipient_id"]

    @staticmethod
    def counterpart(row, principal_id):
        pair = {row["current_sender_id"], row["current_recipient_id"]}
        other = pair - {principal_id}
        return other.pop() if len(pair) == 2 and len(other) == 1 else None

    def peer(self, ctx, identity, uow, *, allow_owner=False):
        """The context of an agent that can be written to in the selected scope."""
        if self.host.owner_directed_target(ctx, identity, uow):
            raise DomainError("not_found", "Recipient is owner-directed and unavailable for agent messages, including replies")
        try:
            peer = self.app.policy.context_for(identity, project_id=ctx.project_id, review_project_id=None, uow=uow)
        except DomainError:
            raise DomainError("not_found", UNAVAILABLE) from None
        owner = uow.repository("installation").get("service") if allow_owner and peer.principal_kind == "human" else None
        if self.scope_visible(peer, ctx.project_id) and (
                peer.principal_kind == "agent" or owner and owner["owner_principal_id"] == identity):
            return peer
        raise DomainError("not_found", UNAVAILABLE)

    def validate(self, ctx, args, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind not in ("agent", "human"):
            raise DomainError("forbidden", "Messages require an agent or owner identity")
        normalize_summary(args.get("summary"))
        body = args["message"]
        if not body.strip():
            raise DomainError("validation_error", "Message cannot be blank")
        parent, ignored, named = self.reply_parent(ctx, args, uow)
        if parent is None:
            recipient = args.get("to_agent_id") or self.reply_sender(ctx, named)
        elif self.collapsed(parent):
            raise DomainError("invalid_transition", "This message is read-only history; send a new message instead")
        else:
            recipient = self.counterpart(parent, ctx.principal_id)
            if args.get("to_agent_id", recipient) != recipient:
                raise DomainError("validation_error", "A reply must keep the current participants")
        if recipient in (None, "", ctx.principal_id):
            raise DomainError("validation_error", "Choose another agent or provide a reply target")
        self.host.validate_recipient(ctx, recipient, parent, uow)
        allowance = getattr(self.host, "message_limit", None)
        limit = allowance(ctx, recipient, uow) if callable(allowance) else None
        if limit and len(body) > limit:
            raise DomainError("validation_error", f"A message to this recipient is at most {limit} characters; this one has {len(body)}. "
                              "Lead with the question, blocker or result and put the details on the Task (its result or a thread note) "
                              "or in a linked file")
        return ctx, self.peer(ctx, recipient, uow, allow_owner=parent is not None), parent, ignored

    def prepare(self, ctx, args, options, uow):
        ctx, *_ = self.validate(ctx, args, uow)
        attribution(ctx, uow, args.get("relay"))
        return PlanBuilder(ctx, "agents_message_send", args, "Send internal message", clock=self.inbox.clock).build()

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, peer, parent, ignored = self.validate(ctx, args, uow)
        identity, now, to_agent = new_id(), timestamp(self.inbox.clock), peer.principal_kind == "agent"
        save_attribution(ctx, uow, "agent_message", identity, args.get("relay"))
        store_message(uow, identity=identity, project_id=ctx.project_id, sender_id=ctx.principal_id, recipient_id=peer.principal_id,
                      body=args["message"], at=now, parent=parent, summary=normalize_summary(args.get("summary")), deliver=to_agent)
        if to_agent:
            self.host.forward_owner_message(uow, kind="agent_message", source_id=identity, sender_id=ctx.principal_id,
                                            worker_id=peer.principal_id, body=args["message"], accepted_at=now)
        row = uow.connection.execute("SELECT * FROM agent_messages WHERE id=?", (identity,)).fetchone()
        return {"message": self.view(row, uow, ctx.principal_id), **({"reply_to_ignored": ignored} if ignored else {})}

    def view(self, row, uow, viewer=None):
        """The message with its original and its current participants; the current ones get replies and deliveries."""
        principals, sender = uow.repository("principals"), row["sender_id"]
        result = {**dict(row), **read_attribution(uow, "agent_message", row["id"], sender)}
        result |= author({"created_by": sender, "author_id": result["author_id"], "recorder_id": sender}, uow)
        for side in ("sender", "recipient"):
            original, current = (principals.get(row[f"{when}{side}_id"]) for when in ("", "current_"))
            result |= {f"{side}_name": original["display_name"] if original else "Unavailable",
                       f"{side}_kind": original and original["kind"],
                       f"current_{side}_name": current["display_name"] if current else "Unavailable"}
        delivery = uow.connection.execute("SELECT acknowledged_at,outcome FROM inbox_deliveries WHERE agent_id=? AND event_id=?",
                                          (row["current_recipient_id"], row["event_id"])).fetchone()
        acknowledged_at, outcome = delivery or (None, None)
        return {**result, "counterpart_id": self.counterpart(row, viewer), "acknowledged_at": acknowledged_at, "outcome": outcome}

    def history(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        limit, me, peer = args.get("limit", 20), ctx.principal_id, args.get("counterpart_id")
        sent, received, ours = "current_sender_id=?", "current_recipient_id=?", [me]
        if peer:
            sent, received, ours = f"{sent} AND {received}", f"{received} AND {sent}", [me, peer]
        where, values = f"project_id IS ? AND event_id>? AND ({sent} OR {received})", [ctx.project_id, args.get("after", 0), *ours, *ours]
        if args.get("thread_id"):
            where, values = where + " AND thread_id=?", [*values, args["thread_id"]]
        rows = uow.connection.execute(f"SELECT * FROM agent_messages WHERE {where} ORDER BY event_id LIMIT ?",
                                      (*values, limit + 1)).fetchall()
        return {"items": [self.view(row, uow, me) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["event_id"] if len(rows) > limit else None}

    def recipients(self, ctx, args, options, uow):
        ctx, found = self.app.current_context(ctx, uow), []
        project = uow.repository("projects").get(ctx.project_id) if ctx.project_id else None
        if project and project["archived_at"] is not None:
            return {"items": [], "projects": []}
        scope = {"project_id": ctx.project_id, "project_slug": project and project["slug"]}
        for row in uow.connection.execute("SELECT agent_id,name,profile_json FROM agent_profiles WHERE status='active' AND agent_id!=? "
                                          "ORDER BY name,agent_id", (ctx.principal_id,)):
            role = json.loads(row["profile_json"]).get("role", {}).get("id")
            if role == "session" or args.get("role_id") not in (None, role):
                continue
            try:
                peer = self.peer(ctx, row["agent_id"], uow)
            except DomainError:
                continue
            found.append({"agent_id": peer.principal_id, "name": row["name"], "display_name": peer.principal.display_name, "role_id": role,
                          **scope})
        return {"items": found, "projects": [scope]}
