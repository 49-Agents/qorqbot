"""``host`` of ``InboxService`` supplies:

* managed_subject(ctx, target, uow): the context of the global worker ``target``; refuses who may not manage it.
* reaches_project(ctx, project, uow): whether the caller has access to the project now.
* private_visible(ctx, source_type, identity, project, uow), integration_visible(selected, source_type, identity, project, uow) and
  event_visible(ctx, row, uow): whether the caller may see it, or None when the source is not one of the host's.
* decorate_before_extensions(ctx, row, item, uow) and decorate_after_extensions(...): add fields to the ``item`` of an event.
* owner_thread_message(row, uow): ``{id, text, record}`` of the owner's message in a private thread, or None.
* augment_subscriptions(service, ctx, result, uow): the listed subscriptions with the host's automatic ones.
* named_tasks(ctx, refs, text, uow): ``{tasks, tasks_total}`` for the readable Tasks that an input names, or ``{}``.
* status_counts(ctx, last_read, uow): the ``status`` of a list."""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import sqlite3

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.actions.models import one_line
from qorqut_operations.actions.writeback import linked_action
from qorqut_operations.application.plans import UUID, PlanBuilder, schema, timestamp, utc_clock
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.discussion.follows import ThreadItem, set_follow
from qorqut_operations.items import UNAVAILABLE
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.records.vocabulary import DOCUMENT_READS
from qorqut_operations.tasks.relocation import moved_location
from qorqut_operations.tasks.scope import task_context
from . import intake
from .event_ids import EVENT_ID
from .events import acknowledgement_note, latest_response, require_methods, row_for, source_summary
from .intake_ledger import LEDGER_EVENT

LOG = logging.getLogger(__name__)
HOST_METHODS = ("managed_subject", "reaches_project", "private_visible", "integration_visible", "event_visible",
                "decorate_before_extensions", "decorate_after_extensions", "owner_thread_message",
                "augment_subscriptions", "named_tasks", "status_counts")
# How many entries an event shows on a page, and how many characters of each.
ENTRY_LIMIT, SIGNOFF_ENTRY_LIMIT, ENTRY_TEXT = 5, 12, 600
# Followed through ``thread_follows``; any other source has a row in ``inbox_subscriptions``, as has the related work of a Task.
THREAD_SOURCES = {"tasks": "task", "actions": "action", "data_tables": "table"}


def visible_types(item_types):
    return {**item_types, **THREAD_SOURCES}


def _name(uow, table, identity, column, missing):
    row = uow.repository(table).get(identity) if identity else None
    return row[column] if row else missing


def _project_slug(uow, project_id):
    return _name(uow, "projects", project_id, "slug", None)


def _entry(uow, kind, body, speaker, whole):
    entry = {"kind": kind, "text": body if whole else body[:ENTRY_TEXT]}
    if len(entry["text"]) < len(body):
        entry["truncated"] = True
    if kind == "note":
        entry["by"] = _name(uow, "principals", speaker, "display_name", "Unknown")
    return entry


class InboxService:
    """Reading an event acknowledges nothing, and it is shown only while the agent may read its source.

    ``items`` and ``related`` look up items and related records, ``sources`` has the handlers of the extensions, ``source_types`` names
    the sources to subscribe to and ``item_types`` their item types. ``message_factory(service)`` makes the ``Messages``."""

    def __init__(self, application, *, items, related, host, sources, source_types, item_types, message_factory, clock=utc_clock):
        require_methods(host, HOST_METHODS, "InboxService needs a host adapter with: ")
        if not callable(message_factory):
            raise TypeError("InboxService needs a message factory")
        self.app, self.items, self.related, self.clock, self.host = application, items, related, clock, host
        self.sources, self.item_types = sources, item_types
        self.subscribable, self.visible_types = (*source_types, *sources.subscribable), visible_types(item_types)
        self.messages = message_factory(self)

    def register(self):
        common = {"supports_signoff": False, "scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context",
                  "resolve_namespace": lambda ctx, args: namespace(ctx.project_id)}
        short, flag = {"type": "string", "minLength": 1, "maxLength": 200}, {"type": "boolean"}
        # The installation owner and the coordinator may name another global agent.
        worker, consumer = {"agent_id": UUID}, {"consumer_id": UUID}

        def register(name, properties, required, description, **handlers):
            self.app.registry.register(OperationDescriptor(name, schema({"scope": {"enum": ["project", "global"]}, **properties}, required),
                                                           description=instruction_text(description), **common, **handlers))

        def read(name, properties, description, **more):
            register(name, properties, (), description, effect_kind="read",
                     read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow), **more)

        def write(name, properties, required, description):
            register(name, properties, required, description, apply=self.apply,
                     prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, uow))

        read("inbox_list", {**consumer, "after": {"type": "integer", "minimum": 0},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "event_id": EVENT_ID},
             "service-read-a-batch-of-your-pending-updates-for", read_outside=self.read_list)
        read("inbox_subscriptions_list", worker, "service-list-authorized-subscriptions-including-automatic-owner-task-follows")
        write("inbox_acknowledge", {
            **consumer, "event_ids": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True, "items": EVENT_ID},
            "outcome": {"type": "string", "maxLength": 2000}, "note_refs": {"type": "array", "maxItems": 100, "items": schema(
                {"event_id": EVENT_ID, "message_id": short, "reviewed_history": flag}, ("event_id",))}}, ("event_ids",),
              "service-acknowledge-exact-handled-events-a-read-or-a")
        write("inbox_subscribe", {"source_type": {"enum": [*self.subscribable]}, "source_id": short, **worker, "include_related": flag},
              ("source_type", "source_id"), "service-follow-an-authorized-item-a-task-action-or")
        write("inbox_unsubscribe", {**worker, "subscription_id": UUID, "source_type": {"enum": [*THREAD_SOURCES]}, "source_id": short}, (),
              "service-remove-an-explicit-subscription-by-subscription-id-or")
        self.messages.register(common)
        self.app.inbox = self
        return self

    def context(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "An agent can consume only its own inbox")
        return ctx

    def subject(self, ctx, args, uow):
        """The agent whose subscriptions these are. Its own rights decide what it may follow, never those of who manages it."""
        target = args.get("agent_id")
        if target is not None and (ctx.principal_kind, ctx.principal_id) != ("agent", target):
            ctx = self.host.managed_subject(ctx, target, uow)
        return self.context(ctx, uow)

    def reaches_project(self, ctx, project, uow):
        return self.host.reaches_project(ctx, project, uow)

    def visible(self, ctx, source_type, identity, project, uow):
        private = self.host.private_visible(ctx, source_type, identity, project, uow)
        if private is not None:
            return private
        handler = self.sources.get(source_type)
        if handler is not None:
            return bool(handler.subscription_visible and handler.subscription_visible(self, ctx, identity, project, uow))
        if source_type not in self.visible_types:
            return False
        try:
            selected = ctx.select_project(project)
            if not (self.host.reaches_project(ctx, project, uow) if project is not None
                    else "read_global_context" in selected.global_capabilities):
                return False
            if project is None and source_type == "tasks":
                selected = task_context(replace(selected, project_id=None), {"scope": "global"}, uow)
                self.app.authorize(selected, self.app.registry.get("tasks_get"), (), uow, namespace="global")
                return bool(uow.repository("tasks", project_id=None).get(identity))
            if source_type in ("principals", "agent_profiles", "context_entities"):
                self.items.resolve(selected, {"type": self.item_types[source_type], "id": identity}, uow, allow_busy=True)
                return True
            integrated = self.host.integration_visible(selected, source_type, identity, project, uow)
            if integrated is None:
                self.related.get(selected, uow, "action_logs" if source_type == "actions" else source_type, identity, allow_busy=True)
            return integrated is None or integrated
        except DomainError as error:
            if error.code in UNAVAILABLE | {"policy_denied"}:
                return False
            raise

    def event_visible(self, ctx, row, uow):
        source, identity, project = row["source_type"], row["source_id"], row["project_id"]
        handler = self.sources.get(source)
        if handler is not None and handler.event_visible is not None:
            return bool(handler.event_visible(self, ctx, row, uow))
        if source == LEDGER_EVENT:
            return intake.keeps_ledger(ctx, uow)
        owned = self.host.event_visible(ctx, row, uow)
        if owned is not None:
            return owned
        if source == "agent_messages":
            message = uow.connection.execute("SELECT * FROM agent_messages WHERE id=?", (identity,)).fetchone()
            return bool(message and message["current_recipient_id"] == ctx.principal_id and not self.messages.collapsed(message)
                        and self.messages.visible(ctx, message))
        if self.visible(ctx, source, identity, project, uow):
            return True
        # The event of a Task that has moved keeps its scope; who may read the Task where it is now may see it.
        location = moved_location(uow, project, identity) if source == "tasks" else None
        if location is not None and self.visible(ctx, source, identity, location, uow):
            return True
        return row["event_type"] == "deleted" and source in ("tasks", "documents") and self._deletion_visible(ctx, row, uow)

    def _deletion_visible(self, ctx, row, uow):
        """Whether the agent could read such a record there, now that the record itself is gone."""
        source, project = row["source_type"], row["project_id"]
        if (project is not None and not self.host.reaches_project(ctx, project, uow)
                or row_for(uow, source, project, row["source_id"])):
            return False
        try:
            selected = ctx.select_project(project)
            if selected.project_id is None and "read_global_context" not in selected.global_capabilities:
                return False
            kind = json.loads(row["visibility_json"]).get("kind") if source == "documents" else None
            descriptor = self.app.registry.get("tasks_get" if source == "tasks" else DOCUMENT_READS.get(kind, "context_get"))
            if selected.project_id is not None:
                descriptor = replace(descriptor, global_capability=None)
            return self.app.policy.resolve(selected, descriptor, (), uow).mode == "allow"
        except DomainError as error:
            if error.code in ("forbidden", "not_found", "operation_unavailable"):
                return False
            raise

    def pending(self, ctx, uow, *, after=0, limit=20):
        found, cursor = [], after
        while len(found) <= limit:
            rows = uow.connection.execute(
                "SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? "
                "AND (d.acknowledged_at IS NULL "
                "OR EXISTS (SELECT 1 FROM signoff_submission_state s WHERE s.event_id=e.id AND s.status<>'handled')) AND e.id>? "
                "ORDER BY e.id LIMIT 200", (ctx.principal_id, cursor)).fetchall()
            if not rows:
                break
            cursor = rows[-1]["id"]
            for row in rows:
                if len(found) <= limit and self.event_visible(ctx, row, uow):
                    found.append(self.page_item(ctx, row, uow))
        return {"items": found[:limit], "next_cursor": found[limit - 1]["id"] if len(found) > limit else None}

    def page_item(self, ctx, row, uow, *, whole=False):
        """The event with the entries that were written with it: the latest ones, cut short, or all of them if ``whole``."""
        item, more = self.event_item(ctx, row, uow), 0
        if row["source_type"] == "signoffs":
            entries, more = self.signoff_entries(ctx, row, uow, whole=whole)
        else:
            entries = self.task_entries(row, uow, whole=whole)
        return {**item, **({"entries_more": more} if more else {}), **({"entries": entries} if entries else {})}

    def task_entries(self, row, uow, *, whole=False):
        """The line that names the change of the Task, then the notes. Who may see the event may read the Task and so its thread."""
        if row["source_type"] != "tasks":
            return []
        return [_entry(uow, "note" if message["kind"] == "comment" else "system", message["body"],
                       message["author_id"] or message["recorder_id"], whole) for message in uow.connection.execute(
            "SELECT kind,body,author_id,recorder_id FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? "
            "AND event_id=? ORDER BY kind<>'system',created_at,id LIMIT ?",
            (row["project_id"], row["source_id"], row["id"], -1 if whole else ENTRY_LIMIT))]

    def signoff_entries(self, ctx, row, uow, *, whole=False):
        """The notes that others wrote, and how many more there are."""
        notes = uow.connection.execute(
            "SELECT n.body,n.created_by,COUNT(*) OVER () AS total FROM json_each(?,'$.note_ids') ids "
            "JOIN signoff_notes n ON n.id=ids.value WHERE n.signoff_id=? AND n.created_by<>? ORDER BY CAST(ids.key AS INTEGER) LIMIT ?",
            (row["visibility_json"], row["source_id"], ctx.principal_id, -1 if whole else SIGNOFF_ENTRY_LIMIT)).fetchall()
        return ([_entry(uow, "note", note["body"], note["created_by"], whole) for note in notes],
                notes[0]["total"] - len(notes) if notes else 0)

    def event_item(self, ctx, row, uow):
        item = {name: row[name] for name in row.keys() if name != "visibility_json"}
        item |= {"project_slug": _project_slug(uow, row["project_id"]),
                 "actor_name": _name(uow, "principals", row["actor_id"], "display_name", "System")}
        source, visibility = row["source_type"], json.loads(row["visibility_json"] or "{}")
        if source == "agent_messages":
            message = uow.connection.execute("SELECT * FROM agent_messages WHERE id=?", (row["source_id"],)).fetchone()
            if message is not None:
                item["message"] = self.messages.view(message, uow, ctx.principal_id)
        if source == "tasks":
            item |= {key: visibility[key] for key in ("outcome_decision", "wake") if visibility.get(key)}
        # A session's end: the "working" Tasks nobody is on since.
        item |= {key: visibility[key] for key in ("unattended_tasks", "unattended_tasks_more") if visibility.get(key)}
        if submission := visibility.get("submission_id"):
            state = uow.connection.execute("SELECT status FROM signoff_submission_state WHERE submission_id=?", (submission,)).fetchone()
            item |= {"submission_id": submission, "submission_schema_version": 1, "submission_status": state[0] if state else "unavailable"}
        if visibility.get("response_note_id"):
            item["has_owner_note"] = True
        self.host.decorate_before_extensions(ctx, row, item, uow)
        handler = self.sources.get(source)
        if handler is not None and handler.pointer is not None:
            field, decorate = handler.pointer
            value = decorate(ctx, row, uow)
            if value is not None:
                item[field] = value
        self.host.decorate_after_extensions(ctx, row, item, uow)
        return item

    def subscriptions(self, ctx, uow):
        found, known = [], {}
        for row in uow.connection.execute("SELECT * FROM inbox_subscriptions WHERE agent_id=? ORDER BY created_at,id", (ctx.principal_id,)):
            source, identity, project = row["source_type"], row["source_id"], row["project_id"]
            # What is left of older follows, which ``thread_follows`` now holds.
            stale = source == "actions" or source == "tasks" and not row["include_related"]
            if not stale and self.visible(ctx, source, identity, project, uow):
                found.append({
                    **dict(row), "project_slug": _project_slug(uow, project),
                    **({"managed_by": "related_work"} if source == "tasks" else {}),
                    "summary": source_summary(row_for(uow, source, project, identity), source)})
                known.setdefault((source, identity, project), found[-1])
        for follow in uow.connection.execute(
                "SELECT * FROM thread_follows WHERE principal_id=? AND following=1 ORDER BY created_at,item_type,item_id",
                (ctx.principal_id,)):
            source = next(source for source, kind in THREAD_SOURCES.items() if kind == follow["item_type"])
            identity, project = follow["item_id"], follow["project_id"]
            record = row_for(uow, "action_logs" if source == "actions" else source, project, identity)
            if record is None or not self.visible(ctx, source, identity, project, uow):
                continue
            if (source, identity, project) not in known:
                found.append({"id": None, "agent_id": ctx.principal_id, "project_id": project, "project_slug": _project_slug(uow, project),
                              "source_type": source, "source_id": identity, "include_related": False,
                              "summary": one_line(record["action_text"]) if source == "actions" else source_summary(record, source)})
            known.get((source, identity, project), found[-1]).update(managed_by="thread_follow", follow_reason=follow["reason"])
        return self.host.augment_subscriptions(self, ctx, found, uow)

    def read(self, operation, ctx, args, uow):
        ctx = self.subject(ctx, args, uow)
        if operation == "inbox_subscriptions_list":
            return {"items": self.subscriptions(ctx, uow)}
        if "event_id" in args:
            return intake.detail(self, ctx, uow, args["event_id"])
        mark = uow.repository("inbox_reads").get(ctx.principal_id)
        return {**intake.listed(self, ctx, uow, after=args.get("after", 0), limit=args.get("limit", 20)),
                "status": self.host.status_counts(ctx, mark and mark["last_read_at"], uow)}

    def read_list(self, ctx, args, options):
        """The read, and then, in a transaction of its own, the mark of when it began: what arrives meanwhile is new next time. The
        answer does not depend on the mark."""
        began, database = timestamp(self.clock), self.app.database
        with database.read() as uow:
            result = self.read("inbox_list", ctx, args, uow)
        if "event_id" not in args:
            try:
                with database.transaction() as uow:
                    self.app.ensure_writes_open(uow)
                    uow.connection.execute("INSERT INTO inbox_reads(agent_id,last_read_at) VALUES(?,?) ON CONFLICT(agent_id) "
                                           "DO UPDATE SET last_read_at=max(last_read_at,excluded.last_read_at)", (ctx.principal_id, began))
            except (DomainError, sqlite3.Error) as error:
                LOG.warning("The inbox read mark was not saved: %s", error)
        return result

    def validate_mutation(self, operation, ctx, args, uow):
        """The agent, and for ``inbox_acknowledge`` the events that it may clear and the ids of those that it cannot see."""
        ctx, events, unavailable = self.subject(ctx, args, uow), [], []

        def invalid(message):
            raise DomainError("validation_error", message)

        if operation == "inbox_acknowledge":
            for identity in args["event_ids"]:
                row = uow.connection.execute(
                    "SELECT e.*,d.acknowledged_at AS delivery_acknowledged_at,d.outcome AS delivery_received_outcome FROM inbox_events e "
                    "JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? AND e.id=?", (ctx.principal_id, identity)).fetchone()
                if row and self.event_visible(ctx, row, uow):
                    events.append(row)
                else:
                    unavailable.append(identity)
            if not events:
                raise DomainError("not_found", "Inbox item is unavailable")
            refs = args.get("note_refs", [])
            for ref in refs:
                if ref["event_id"] not in args["event_ids"]:
                    invalid(f"note_refs names event {ref['event_id']}, which is not in event_ids")
            self.require_owner_notes(events, [ref for ref in refs if ref["event_id"] not in unavailable], uow)
            return ctx, events, unavailable
        if operation == "inbox_subscribe" and args.get("include_related") and args["source_type"] != "tasks":
            invalid("Only Task follows can include related work")
        if operation == "inbox_unsubscribe" and [name in args for name in ("subscription_id", "source_type", "source_id")] not in (
                [True, False, False], [False, True, True]):
            invalid("Name a subscription_id, or a Task, Action or Table source_type with its source_id")
        if "source_type" in args:
            if not self.visible(ctx, args["source_type"], args["source_id"], ctx.project_id, uow):
                raise DomainError("not_found", "Subscription target is unavailable")
        else:
            row = uow.connection.execute("SELECT agent_id FROM inbox_subscriptions WHERE id=?", (args["subscription_id"],)).fetchone()
            if row and row["agent_id"] != ctx.principal_id:
                raise DomainError("not_found", "Subscription is unavailable")
        return ctx, events, unavailable

    def expected_note(self, row, uow):
        """The id of the owner's note that must be read to clear this event, or None; and whether nobody can tell which it is. An older
        event did not keep the id, and the Signoff has the note of its latest response only."""
        if row["source_type"] != "signoffs" or "response_submitted" not in row["event_type"].split(","):
            return None, False
        visibility = json.loads(row["visibility_json"] or "{}")
        if "response_note_id" in visibility:
            return visibility["response_note_id"], False
        note = acknowledgement_note(uow, row["source_id"]) or None
        if note is None or latest_response(uow, row["source_id"]) == row["id"]:
            return note, False
        return None, True

    def require_owner_notes(self, events, refs, uow):
        """Refuses the whole call unless ``refs`` name the owner's note that comes with each response."""
        known, by_event = {row["id"] for row in events}, {}
        for ref in refs:
            event = ref["event_id"]
            if event not in known:
                raise DomainError("validation_error", f"note_refs names event {event}, which is not in event_ids")
            if event in by_event:
                raise DomainError("validation_error", f"note_refs names event {event} twice")
            by_event[event] = ref
        for row in events:
            if row["delivery_acknowledged_at"] is not None:
                continue
            event, signoff, ref = row["id"], row["source_id"], by_event.get(row["id"], {})
            # Received before, but not handled yet: a note is not asked for again, though one that is named must be right.
            received = bool(json.loads(row["visibility_json"] or "{}").get("submission_id") and "delivery_received_outcome" in row.keys()
                            and row["delivery_received_outcome"] is not None)
            if received and not ref.get("message_id"):
                continue
            expected, ambiguous = self.expected_note(row, uow)
            if ambiguous and not received and not ref.get("reviewed_history"):
                raise DomainError("owner_note_unread", f"Event {event} predates note tracking and a later response replaced its decision. "
                                  f"Read the notes of signoff {signoff} with signoffs_notes_list, handle the owner input, then retry with "
                                  f'note_refs [{{"event_id": {event}, "reviewed_history": true}}]. No event in this call was acknowledged.')
            if expected is not None and ref.get("message_id") != expected:
                raise DomainError("owner_note_unread", f"Event {event} carries an owner note. Read signoff {signoff} with signoffs_get, "
                                  f'handle what the owner wrote, then retry with note_refs [{{"event_id": {event}, "message_id": '
                                  "<decision.message_id>}]. No event in this call was acknowledged.")

    def prepare(self, operation, ctx, args, uow):
        self.validate_mutation(operation, ctx, args, uow)
        # The plan is the caller's own, also when it names another agent.
        return PlanBuilder(self.app.current_context(ctx, uow), operation, args, "Manage inbox", clock=self.clock).build()

    def apply(self, ctx, plan, uow):
        args, operation = plain(plan.arguments), plan.operation_name
        ctx, events, unavailable = self.validate_mutation(operation, ctx, args, uow)
        if operation == "inbox_acknowledge":
            return self._acknowledge(ctx, [row["id"] for row in events], unavailable, args.get("outcome", ""), uow)
        if operation == "inbox_unsubscribe":
            if "source_type" in args:
                return self.unfollow(ctx, args, uow)
            uow.connection.execute("DELETE FROM inbox_subscriptions WHERE id=? AND agent_id=?", (args["subscription_id"], ctx.principal_id))
            return {"unsubscribed": args["subscription_id"]}
        if args["source_type"] in THREAD_SOURCES:
            return self.follow(ctx, args, uow)
        return {"subscription_id": self._subscribe(ctx, args, bool(args.get("include_related")), uow)}

    def _acknowledge(self, ctx, named, unavailable, outcome, uow):
        """An owner's response is cleared by handling it. Until then only its receipt is noted, as the ``outcome``."""
        unhandled = {event for event, in uow.connection.execute(
            f"SELECT event_id FROM signoff_submission_state WHERE status<>'handled' AND event_id IN {marks(named)}", named)}
        cleared, waiting = ([event for event in named if (event in unhandled) == left] for left in (False, True))
        for changes, values, events in (("outcome=?", (outcome,), waiting),
                                        ("outcome=?,acknowledged_at=?", (outcome, timestamp(self.clock)), cleared)):
            uow.connection.executemany(f"UPDATE inbox_deliveries SET {changes} WHERE agent_id=? AND event_id=? AND acknowledged_at IS NULL",
                                       [(*values, ctx.principal_id, event) for event in events])
        still_pending = [{"event_id": event, "reason": "an owner response stays until inbox_resolve has recorded every ask in it"}
                         for event in waiting]
        return {"acknowledged": cleared, **({"still_pending": still_pending} if still_pending else {}),
                **({"unavailable": unavailable} if unavailable else {})}

    def _subscription(self, ctx, args, uow):
        row = uow.connection.execute(
            "SELECT id FROM inbox_subscriptions WHERE agent_id=? AND project_id IS ? AND source_type=? AND source_id=?",
            (ctx.principal_id, ctx.project_id, args["source_type"], args["source_id"])).fetchone()
        return row and row[0]

    def _subscribe(self, ctx, args, include_related, uow):
        identity = self._subscription(ctx, args, uow) or new_id()
        uow.connection.execute(
            "INSERT INTO inbox_subscriptions(id,agent_id,project_id,source_type,source_id,include_related,created_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET include_related=excluded.include_related",
            (identity, ctx.principal_id, ctx.project_id, args["source_type"], args["source_id"], int(include_related),
             timestamp(self.clock)))
        return identity

    def thread_item(self, ctx, args, uow):
        source, identity = args["source_type"], args["source_id"]
        if source != "actions":
            return ThreadItem(ctx.project_id, THREAD_SOURCES[source], identity)
        action = linked_action(ctx, uow, identity)
        if action is None:
            raise DomainError("not_found", "Subscription target is unavailable")
        return ThreadItem(action["project_id"], "action", identity)

    def _set_follow(self, ctx, args, following, uow):
        state = set_follow(uow, self.thread_item(ctx, args, uow), ctx.principal_id, following)
        return {"following": state["following"], "source_type": args["source_type"], "source_id": args["source_id"]}

    def follow(self, ctx, args, uow):
        result = self._set_follow(ctx, args, True, uow)
        if args["source_type"] == "tasks" and "include_related" in args:
            result["subscription_id"] = self.related_work(ctx, args, bool(args["include_related"]), uow)
        return result

    def unfollow(self, ctx, args, uow):
        return self._set_follow(ctx, args, False, uow)

    def related_work(self, ctx, args, wanted, uow):
        """The id of the subscription to the related work of the Task, or None once there is none."""
        task = {**args, "source_type": "tasks"}
        if wanted:
            return self._subscribe(ctx, task, True, uow)
        uow.connection.execute("DELETE FROM inbox_subscriptions WHERE id=?", (self._subscription(ctx, task, uow),))
        return None
