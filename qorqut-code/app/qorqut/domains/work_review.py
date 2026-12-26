import json

from qorqut.domains.card_outcomes import CARD, DONE_AT, EXECUTION, TRIED, CardOutcomes
from qorqut.domains.owner_inputs import MAX_HOURS, PAGE_LIMIT, TELEGRAM, TIME, cut, has_telegram, stamp
from qorqut.domains.records_health import CHECKS, HEALTH, PARKED_STALE, TOTALS, WORK, WORKING_STALE
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.contracts import DomainError, InvocationOptions
from qorqut_operations.project_lifecycle import in_active_project
from qorqut_operations.tasks.workers import People

TEXT, TITLE = 200, 120  # characters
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
SCHEMA = schema({"scope": {"const": "global"}, "hours": {"type": "integer", "minimum": 1, "maximum": MAX_HOURS}, "since": TIME,
                 "until": TIME, "agent_id": UUID, "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_LIMIT}})


def _within(at, actor):
    return f"{at}>=:since AND {at}<:until AND (:actor IS NULL OR {actor}=:actor)"


# What follows FROM in each read; all bind :since, :until and :actor.
# An archived Task counts: archiving does not undo the work of its day.
WORK_TASK = ("coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' AND " + in_active_project("t.project_id"))
TASK = "t.project_id AS project_id, t.id AS id, t.title AS title, t.status AS status, t.fields_json AS fields_json"
CREATED = f"tasks t WHERE {_within('t.created_at', 't.created_by')} AND {WORK_TASK}"
CHANGES = ("thread_messages m JOIN tasks t ON t.project_id IS m.project_id AND t.id=m.item_id "
           f"WHERE m.kind='system' AND m.item_type='task' AND {_within('m.created_at', 'm.recorder_id')} AND {WORK_TASK}")
# Read from the change that a Task write's system line carries.
_FROM, _TO = (f"json_extract(m.change_json,'$.{end}') {{}} ('done','cancelled')" for end in ("from", "to"))
CHANGED = {"closed": _TO.format("IN"), "reopened": f"{_FROM.format('IN')} AND {_TO.format('NOT IN')}",
           "workers_changed": "EXISTS (SELECT 1 FROM json_each(m.change_json,'$.fields') f WHERE f.value='workers')"}
ACTOR = "coalesce(a.performed_by,a.recorded_by)"
ACTIONS = f"action_logs a WHERE {in_active_project('a.project_id')} AND a.withdrawn=0 AND {_within('a.created_at', ACTOR)}"
NOTES = ("thread_messages m JOIN principals p ON p.id=m.author_id AND p.kind='agent' WHERE m.kind='comment' "
         f"AND {in_active_project('m.project_id')} AND coalesce(json_extract(m.attribution_json,'$.audience'),'')='owner' "
         f"AND {_within('m.created_at', 'm.author_id')}")
THREAD_REPLIES = ("owner_conversation_messages m JOIN owner_conversations c ON c.id=m.conversation_id WHERE c.peer_agent_id IS NULL "
                  "AND m.author_role='coordinator' AND m.created_at>=:since AND m.created_at<:until")
CHAT_REPLIES = f"native_replies r WHERE {_within('r.completed_at', 'r.agent_id')} AND (r.origin='user' OR r.user_work=1)"
TELEGRAM_SENT = f"({TELEGRAM}) m WHERE m.result='sent' AND {_within('m.at', 'm.actor')}"


class WorkReview:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def register(self):
        self.runtime.registry.register(OperationDescriptor("work_review_get", SCHEMA, description=DESCRIPTION, read=self.read,
                                                           effect_kind="read", **HEALTH))
        self.runtime.work_review = self
        return self

    def read(self, ctx, args, options, uow):
        inputs = self.runtime.owner_inputs
        ctx, window = inputs.caller(ctx, uow).ctx, inputs.window(args)
        review, found = _Review(self.app, ctx, uow, window, args, inputs.clock()), {"since": window["since"], "until": window["until"]}
        for name in ("carried_out", "tasks", "actions", "signoffs", "owner_facing", "standing_now"):
            try:
                found[name] = getattr(review, name)()
            except DomainError as error:
                found[name] = {"unavailable": error.code}
        return found


class _Review:
    def __init__(self, app, ctx, uow, window, args, now):
        self.app, self.ctx, self.uow, self.now, self.names = app, ctx, uow, now, {}
        self.people = People(uow)
        self.limit = args.get("limit")
        self.period = {"since": window["since"], "until": window["until"], "actor": args.get("agent_id")}

    def allowed(self, operation):
        self.app.authorize(self.ctx, self.app.registry.get(operation), (), self.uow, namespace="global")

    def rows(self, sql, **values):
        return self.uow.connection.execute(sql, {**self.period, **values}).fetchall()

    def who(self, identity):
        if identity not in self.names:
            row = self.uow.connection.execute("SELECT display_name FROM principals WHERE id=?", (identity,)).fetchone()
            self.names[identity] = {"id": identity, "name": row[0] if row else None}
        return self.names[identity]

    def counted(self, body, actor):
        rows = self.rows(f"SELECT {actor} AS actor, count(*) AS n FROM {body} GROUP BY actor ORDER BY n DESC, actor")
        return {"count": sum(count for _, count in rows), "by": [{**self.who(identity), "count": count} for identity, count in rows]}

    def listed(self, body, actor, at, order, columns, build):
        """``counted`` by known actors, with the newest items, oldest first, and how many older ones were left out."""
        found = self.counted(body, actor)
        rows = self.rows(f"SELECT {at} AS at, {actor} AS actor, {columns} FROM {body} ORDER BY {order} DESC LIMIT :limit",
                         limit=self.limit or 30) if found["count"] else []
        return {"count": found["count"], "by": [row for row in found["by"] if row["id"] is not None], "items": [build(row) for row in reversed(rows)],
                "more": found["count"] - len(rows)}

    def carried_out(self):
        cards, limit = CardOutcomes(self.app, self.ctx, self.uow), self.limit or PAGE_LIMIT
        since, until, actor = self.period.values()
        body, values = f"{TRIED} AND {DONE_AT}>=? AND {DONE_AT}<? AND (? IS NULL OR s.proposer_principal_id=?)", (since, until, actor, actor)
        results = dict(map(tuple, cards.rows(f"{EXECUTION} AS result,count(*) AS n", body, values,
                                             "GROUP BY result ORDER BY n DESC,result")))
        count = sum(results.values())
        if count > limit:
            # Cut between two moments, so that reading on until the first one shown leaves none out.
            since = cards.rows(f"{DONE_AT} AS at", body, values, "ORDER BY at DESC LIMIT 1 OFFSET ?", (limit - 1,))[0]["at"]
        rows = cards.rows(CARD, body, (since, *values[1:]), "ORDER BY done_at,s.id")
        found = {"count": count, "results": results, "items": [{"at": row["done_at"], **cards.line(row)} for row in rows],
                 "more": count - len(rows)}
        if found["more"]:
            only = f', agent_id="{actor}"' if actor else ""
            found["read_on"] = f'work_review_get(since="{values[0]}", until="{since}"{only}) reads the {found["more"]} older ones'
        return found

    def tasks(self):
        self.allowed("tasks_overview")

        def task(row):
            return {"at": row["at"], "task": {"id": row["id"], "project_id": row["project_id"], "title": cut(row["title"], TITLE),
                                              "status": row["status"]}, "by": self.who(row["actor"])}

        def created(row):
            workers = [self.people.marked(worker, self.who(worker)["name"] or worker) for worker in json.loads(row["workers"] or "[]")]
            return {**task(row), "workers": workers}

        def changed(row):
            return {**task(row), "change": cut(row["body"], TEXT)}

        def closed(row):
            line = (json.loads(row["fields_json"] or "{}").get("$task") or {}).get("status_line")
            return changed(row) | ({"status_line": cut(line, TEXT)} if line else {})

        return {"created": self.listed(CREATED, "t.created_by", "t.created_at", "t.created_at DESC, t.id",
                                       f"t.worker_ids_json AS workers, {TASK}", created),
                **{name: self.listed(f"{CHANGES} AND {condition}", "m.recorder_id", "m.created_at", "m.created_at DESC, m.id",
                                     f"m.body AS body, {TASK}", closed if name == "closed" else changed)
                   for name, condition in CHANGED.items()}}

    def actions(self):
        self.allowed("actions_list")
        return self.listed(ACTIONS, ACTOR, "a.occurred_at", "a.created_at DESC, a.id",
                           "a.id AS id, a.project_id AS project_id, a.action_text AS text",
                           lambda row: {"at": row["at"], "id": row["id"], "project_id": row["project_id"],
                                        "text": cut(row["text"], TEXT), "by": self.who(row["actor"])})

    def signoffs(self):
        self.allowed("signoffs_list")
        service, actor = self.app.signoffs, self.period["actor"]
        if service is None:
            raise DomainError("operation_unavailable", "Signoffs are not installed")

        def shown(read, moment, *extra):
            found = read(self.ctx, self.uow, since=self.period["since"], until=self.period["until"], limit=self.limit or 30)
            items = [item for item in found["items"] if actor in (None, item["proposer_principal_id"])]
            return {"count": found["count"] if actor is None else len(items), "more": found["count"] - len(found["items"]),
                    "items": [{"at": item[moment], "id": item["id"], "project_id": item["review_project_id"],
                               "title": cut(item["title"], TITLE), "state": item["state"], "category": item["category"],
                               "by": item["proposer_display_name"] or None, **{name: item[name] for name in extra}}
                              for item in reversed(items)]}

        return {"proposed": shown(service.recent_proposals, "created_at"),
                "decided": shown(service.recent_outcomes, "updated_at", "decision_state")}

    def owner_facing(self):
        found = {"notes_for_owner": self.counted(NOTES, "m.author_id"),
                 "thread_replies": self.rows(f"SELECT count(*) FROM {THREAD_REPLIES}")[0][0],
                 "chat_replies": self.counted(CHAT_REPLIES, "r.agent_id")}
        if has_telegram(self.uow.connection):
            found["telegram_messages"] = self.counted(TELEGRAM_SENT, "m.actor")
        return found

    def standing_now(self):
        self.allowed("tasks_overview")
        moments = {"working_before": stamp(self.now - WORKING_STALE), "parked_before": stamp(self.now - PARKED_STALE)}
        # Counted as records_health counts them, so that the two reads agree on what is stale.
        bodies = {"open_work_tasks": TOTALS["open_work_tasks"],
                  **{name: CHECKS[name][1] for name in ("open_without_worker", "working_untouched", "parked_untouched",
                                                        "parked_without_wake_time")},
                  "needs_owner_input": f"tasks t WHERE {WORK} AND t.status='needs_input'"}
        found = {"as_of": stamp(self.now),
                 **{name: self.rows(f"SELECT count(*) FROM {body}", **moments)[0][0] for name, body in bodies.items()}}
        try:
            self.allowed("signoffs_list")
            args = self.app.registry.bind_arguments("signoffs_list", {"scope": "global", "states": ["pending"], "limit": 1})
            pending = self.app.registry.get("signoffs_list").read(self.ctx, args, InvocationOptions(), self.uow)
            to_read = pending.get("to_read", 0)
            report = self.app.signoffs.latest_acknowledge(self.ctx, self.uow) if self.app.signoffs is not None else None
            return {**found, "unacknowledged": to_read, "pending_signoffs": pending["counts"]["pending"] - to_read,
                    "last_report": report and {
                        "at": report["created_at"], "id": report["id"], "title": cut(report["title"], TITLE), "state": report["state"],
                        "acknowledged_at": (report["decision"] or {}).get("at") if report["state"] == "answered" else None}}
        except DomainError:
            return {**found, **dict.fromkeys(("pending_signoffs", "unacknowledged", "last_report"))}
