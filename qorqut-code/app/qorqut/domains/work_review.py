"""What the records say was done over a period: a read for the owner and the coordinator.

``work_review_get`` is the companion of ``conversation_history_search``. That read lists what the owner asked; this one lists
what was recorded as done in the same period, so the two can be compared without relying on anyone's memory:

* ``carried_out``: everything the owner's approval sent or changed, each with who it went to, when it was carried out and its
  id. It is the list to look in before saying that something was not done;
* ``tasks``: Tasks created, closed, reopened and handed to other Workers, from the Task rows and the system line every
  Task write leaves in its thread;
* ``actions``: Actions recorded;
* ``signoffs``: proposals put to the owner and proposals decided;
* ``owner_facing``: how many notes agents posted for the owner, replies in the private owner threads, completed chat
  replies and Telegram messages to the owner, per agent;
* ``standing_now``: how much open work there is now and how much of it is unassigned, stale or waiting on the owner,
  and the reports put to the owner to read: how many are unacknowledged and when the last one was posted.
  The list itself is ``tasks_overview(view="holders")``; it is not repeated here.

Each section is read with the caller's grant for the equivalent read, and one that cannot be read is returned as
``{"unavailable": code}`` while the others still answer. Every list is capped and says how many it left out. Records of
archived projects are left out of every section. Nothing is written.
"""
from __future__ import annotations

import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.project_lifecycle import in_active_project
from qorqut_operations.contracts import DomainError, InvocationOptions
from qorqut_operations.tasks.workers import People

from qorqut.domains.card_outcomes import CARD, DONE_AT, EXECUTION, TRIED, CardOutcomes
from qorqut.domains.owner_inputs import MAX_HOURS, PAGE_LIMIT, TELEGRAM, TIME, cut, has_telegram, stamp
from qorqut.domains.records_health import CHECKS, PARKED_STALE, TOTALS, WORK, WORKING_STALE

DEFAULT_ITEMS = 30
TEXT = 200
DESCRIPTION = (
    "Owner and coordinator read. What the records say was done in a period, to set beside conversation_history_search for the same "
    "period. Choose it with hours (default 24) or since/until (ISO-8601 with a UTC offset); agent_id keeps one agent's work. "
    "carried_out: everything sent or changed through a Signoff in the period, oldest first, each with at (when it was carried "
    "out), id, operation, about (first who it went to) and result: completed or applied means carried out, queued not yet "
    "ended, any other that it was not confirmed. results counts them. It lists 100 unless limit says fewer; when it is cut, "
    "read_on is the call that reads the older ones. Before you report that something was not sent or not done, look here for "
    "that person. tasks: created, closed (with the Task's status line), reopened and workers_changed (delegations and "
    "hand-backs), each with count, by (who did how many) and the newest items, oldest first; more says how many older ones were left out: "
    "read them with until set to the at of the oldest one shown. "
    "actions: Actions recorded. signoffs: proposed and decided. owner_facing: counts of notes posted for the owner, replies "
    "in private owner threads, completed chat replies and Telegram messages sent to the owner per agent. standing_now: open "
    "work now, and how much of it has no Worker, is stale or waits on the owner; read tasks_overview(view=\"holders\") for the list. pending_signoffs counts "
    "decisions waiting on the owner; unacknowledged counts reports posted for the owner to read (form.kind=acknowledge) that "
    "are not acknowledged yet, and last_report is the newest such report: at, title, state and acknowledged_at. A section that cannot be "
    "read is {unavailable: code}. A record here shows that something was written, not that an ask was met: read the Task, "
    "Action or Signoff before you call it done. Changes nothing.")
SCHEMA = schema({
    "scope": {"const": "global"},
    "hours": {"type": "integer", "minimum": 1, "maximum": MAX_HOURS},
    "since": TIME, "until": TIME,
    "agent_id": UUID,
    "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_LIMIT},
})

# Work, not the Customer, Story or Email records that are stored as Tasks too. An archived Task still counts: closing
# and archiving it on the same day does not make the work disappear from that day. A Task of an archived project does not.
PLAIN = ("coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' AND "
         + in_active_project("t.project_id"))
TASK = "t.project_id AS project_id, t.id AS id, t.title AS title, t.status AS status, t.fields_json AS fields_json"
CHANGES = ("thread_messages m JOIN tasks t ON t.project_id IS m.project_id AND t.id=m.item_id "
           f"WHERE m.kind='system' AND m.item_type='task' AND m.created_at>=:since AND m.created_at<:until AND {PLAIN} "
           "AND (:actor IS NULL OR m.recorder_id=:actor)")
# What a Task write's system line says it changed (``tasks.events.describe``).
CHANGED = {
    "closed": "json_extract(m.change_json,'$.to') IN ('done','cancelled')",
    "reopened": ("json_extract(m.change_json,'$.from') IN ('done','cancelled') "
                 "AND json_extract(m.change_json,'$.to') NOT IN ('done','cancelled')"),
    "workers_changed": "EXISTS (SELECT 1 FROM json_each(m.change_json,'$.fields') f WHERE f.value='workers')",
}
CREATED = (f"tasks t WHERE t.created_at>=:since AND t.created_at<:until AND {PLAIN} "
           "AND (:actor IS NULL OR t.created_by=:actor)")
ACTIONS = (f"action_logs a WHERE {in_active_project('a.project_id')} AND a.withdrawn=0 AND a.created_at>=:since AND a.created_at<:until "
           "AND (:actor IS NULL OR coalesce(a.performed_by,a.recorded_by)=:actor)")
NOTES = ("thread_messages m JOIN principals p ON p.id=m.author_id AND p.kind='agent' WHERE m.kind='comment' "
         f"AND {in_active_project('m.project_id')} "
         "AND coalesce(json_extract(m.attribution_json,'$.audience'),'')='owner' AND m.created_at>=:since AND m.created_at<:until "
         "AND (:actor IS NULL OR m.author_id=:actor)")
THREAD_REPLIES = ("owner_conversation_messages m JOIN owner_conversations c ON c.id=m.conversation_id WHERE c.peer_agent_id IS NULL "
                  "AND m.author_role='coordinator' AND m.created_at>=:since AND m.created_at<:until")
TELEGRAM_SENT = f"({TELEGRAM}) m WHERE m.result='sent' AND m.at>=:since AND m.at<:until AND (:actor IS NULL OR m.actor=:actor)"
CHAT_REPLIES = ("native_replies r WHERE r.completed_at>=:since AND r.completed_at<:until AND (r.origin='user' OR r.user_work=1) "
                "AND (:actor IS NULL OR r.agent_id=:actor)")
STANDING = ("open_without_worker", "working_untouched", "parked_untouched", "parked_without_wake_time")


class WorkReview:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            "work_review_get", SCHEMA, description=DESCRIPTION, read=self.read, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", effect_kind="read", supports_signoff=False,
            exposure=frozenset({"mcp", "dashboard"}), resolve_namespace=lambda ctx, args: "global"))
        self.runtime.work_review = self
        return self

    def read(self, ctx, args, options, uow):
        inputs = self.runtime.owner_inputs
        # The same two readers and the same period as the owner's messages this is set beside.
        reading = inputs.caller(ctx, uow)
        window = inputs.window(args)
        review = _Review(self, reading.ctx, uow, window, args, inputs.clock())
        return {"since": window["since"], "until": window["until"],
                **{name: review.section(name) for name in ("carried_out", "tasks", "actions", "signoffs", "owner_facing", "standing_now")}}


class _Review:
    """One answer: the period, the caller and the names already looked up."""

    def __init__(self, service, ctx, uow, window, args, now):
        self.app, self.ctx, self.uow, self.connection, self.now = service.app, ctx, uow, uow.connection, now
        self.limit, self.carried_limit = args.get("limit", DEFAULT_ITEMS), args.get("limit", PAGE_LIMIT)
        self.period = {"since": window["since"], "until": window["until"], "actor": args.get("agent_id")}
        self.names, self.people = {}, People(uow)

    def section(self, name):
        try:
            return getattr(self, name)()
        except DomainError as error:
            return {"unavailable": error.code}

    def allowed(self, operation):
        """The caller's own grant for the read this section stands for; a section is never wider than that read."""
        self.app.authorize(self.ctx, self.app.registry.get(operation), (), self.uow, namespace="global")

    # ----- shared shapes ---------------------------------------------------------------------------------------------

    def who(self, identity):
        if identity not in self.names:
            row = self.connection.execute("SELECT display_name FROM principals WHERE id=?", (identity,)).fetchone()
            self.names[identity] = {"id": identity, "name": row[0] if row else None}
        return self.names[identity]

    def listed(self, body, actor, columns, order, build):
        """``{count, by, items, more}`` of one bounded query: every actor's count, and the newest items oldest first."""
        count = self.connection.execute(f"SELECT count(*) FROM {body}", self.period).fetchone()[0]
        by = [{**self.who(row[0]), "count": row[1]} for row in self.connection.execute(
            f"SELECT {actor} AS actor, count(*) AS n FROM {body} GROUP BY actor ORDER BY n DESC, actor", self.period)
              if row[0] is not None] if count else []
        rows = self.connection.execute(f"SELECT {columns} FROM {body} ORDER BY {order} DESC LIMIT :limit",
                                       {**self.period, "limit": self.limit}).fetchall() if count else []
        return {"count": count, "by": by, "items": [build(row) for row in reversed(rows)], "more": count - len(rows)}

    def counted(self, body, actor):
        rows = self.connection.execute(f"SELECT {actor} AS actor, count(*) AS n FROM {body} GROUP BY actor ORDER BY n DESC, actor",
                                       self.period).fetchall()
        return {"count": sum(row[1] for row in rows), "by": [{**self.who(row[0]), "count": row[1]} for row in rows]}

    @staticmethod
    def task(row):
        return {"id": row["id"], "project_id": row["project_id"], "title": cut(row["title"], 120), "status": row["status"]}

    # ----- sections --------------------------------------------------------------------------------------------------

    def carried_out(self):
        cards = CardOutcomes(self.app, self.ctx, self.uow)
        since, until, actor = self.period["since"], self.period["until"], self.period["actor"]
        body = f"{TRIED} AND {DONE_AT}>=? AND {DONE_AT}<? AND (? IS NULL OR s.proposer_principal_id=?)"
        values = (since, until, actor, actor)
        results = dict(tuple(row) for row in cards.rows(f"{EXECUTION} AS result,count(*) AS n", body, values,
                                                        "GROUP BY result ORDER BY n DESC,result"))
        count = sum(results.values())
        if count > self.carried_limit:
            # Cards that ended at the same moment stay together, so reading on until that moment leaves none out.
            oldest = cards.rows(f"{DONE_AT} AS at", body, values, "ORDER BY at DESC LIMIT 1 OFFSET ?", (self.carried_limit - 1,))
            values = (oldest[0]["at"], *values[1:])
        rows = cards.rows(CARD, body, values, "ORDER BY done_at,s.id")
        found = {"count": count, "results": results, "items": [{"at": row["done_at"], **cards.line(row)} for row in rows],
                 "more": count - len(rows)}
        if found["more"]:
            found["read_on"] = (f'work_review_get(since="{since}", until="{values[0]}"' + (f', agent_id="{actor}"' if actor else "")
                                + f") reads the {found['more']} older ones")
        return found

    def tasks(self):
        self.allowed("tasks_overview")

        def change(row):
            return {"at": row["at"], "task": self.task(row), "by": self.who(row["actor"]), "change": cut(row["body"], TEXT)}

        def closed(row):
            line = (json.loads(row["fields_json"] or "{}").get("$task") or {}).get("status_line")
            return {**change(row), **({"status_line": cut(line, TEXT)} if line else {})}

        def created(row):
            workers = [self.people.marked(identity, self.who(identity)["name"] or identity)
                       for identity in json.loads(row["workers"] or "[]")]
            return {"at": row["at"], "task": self.task(row), "by": self.who(row["actor"]), "workers": workers}

        found = {"created": self.listed(CREATED, "t.created_by", f"t.created_at AS at, t.created_by AS actor, "
                                        f"t.worker_ids_json AS workers, {TASK}", "t.created_at DESC, t.id", created)}
        for name, condition in CHANGED.items():
            found[name] = self.listed(f"{CHANGES} AND {condition}", "m.recorder_id",
                                      f"m.created_at AS at, m.recorder_id AS actor, m.body AS body, {TASK}",
                                      "m.created_at DESC, m.id", closed if name == "closed" else change)
        return found

    def actions(self):
        self.allowed("actions_list")
        return self.listed(ACTIONS, "coalesce(a.performed_by,a.recorded_by)",
                           "a.occurred_at AS at, a.id AS id, a.project_id AS project_id, a.action_text AS text, "
                           "coalesce(a.performed_by,a.recorded_by) AS actor", "a.created_at DESC, a.id",
                           lambda row: {"at": row["at"], "id": row["id"], "project_id": row["project_id"],
                                        "text": cut(row["text"], TEXT), "by": self.who(row["actor"])})

    def signoffs(self):
        self.allowed("signoffs_list")
        service = self.app.signoffs
        if service is None:
            raise DomainError("operation_unavailable", "Signoffs are not installed")
        actor = self.period["actor"]

        def shown(found, moment, extra=()):
            items = [item for item in found["items"] if actor is None or item["proposer_principal_id"] == actor]
            return {"count": found["count"] if actor is None else len(items), "more": found["count"] - len(found["items"]),
                    "items": [{"at": item[moment], "id": item["id"], "project_id": item["review_project_id"],
                               "title": cut(item["title"], 120), "state": item["state"], "category": item["category"],
                               "by": item["proposer_display_name"] or None, **{name: item[name] for name in extra}}
                              for item in reversed(items)]}

        period = {"since": self.period["since"], "until": self.period["until"], "limit": self.limit}
        return {"proposed": shown(service.recent_proposals(self.ctx, self.uow, **period), "created_at"),
                "decided": shown(service.recent_outcomes(self.ctx, self.uow, **period), "updated_at",
                                 ("decision_state",))}

    def owner_facing(self):
        replies = self.connection.execute(f"SELECT count(*) FROM {THREAD_REPLIES}", self.period).fetchone()[0]
        return {"notes_for_owner": self.counted(NOTES, "m.author_id"), "thread_replies": replies,
                "chat_replies": self.counted(CHAT_REPLIES, "r.agent_id"),
                **({"telegram_messages": self.counted(TELEGRAM_SENT, "m.actor")} if has_telegram(self.connection) else {})}

    def standing_now(self):
        self.allowed("tasks_overview")
        moment = {"working_before": stamp(self.now - WORKING_STALE), "parked_before": stamp(self.now - PARKED_STALE)}

        def count(body):
            return self.connection.execute(f"SELECT count(*) FROM {body}",
                                           {name: value for name, value in moment.items() if ":" + name in body}).fetchone()[0]

        # The same definitions records_health counts by, so the two reads never disagree about what stale means.
        found = {"as_of": stamp(self.now), "open_work_tasks": count(TOTALS["open_work_tasks"]),
                 **{name: count(CHECKS[name][1]) for name in STANDING},
                 "needs_owner_input": count(f"tasks t WHERE {WORK} AND t.status='needs_input'")}
        try:
            self.allowed("signoffs_list")
            listing = self.app.registry.get("signoffs_list")
            arguments = self.app.registry.bind_arguments("signoffs_list", {"scope": "global", "states": ["pending"], "limit": 1})
            pending = listing.read(self.ctx, arguments, InvocationOptions(), self.uow)
            # A report waiting to be read is not a decision waiting on the owner; the two are counted apart.
            found["unacknowledged"] = pending.get("to_read", 0)
            found["pending_signoffs"] = pending["counts"]["pending"] - found["unacknowledged"]
            report = self.app.signoffs.latest_acknowledge(self.ctx, self.uow) if self.app.signoffs is not None else None
            found["last_report"] = report and {
                "at": report["created_at"], "id": report["id"], "title": cut(report["title"], 120), "state": report["state"],
                "acknowledged_at": (report["decision"] or {}).get("at") if report["state"] == "answered" else None}
        except DomainError:
            found["pending_signoffs"] = found["unacknowledged"] = found["last_report"] = None
        return found


__all__ = ["WorkReview"]
