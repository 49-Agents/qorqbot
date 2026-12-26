"""One true page of a Project, worked out from the caller's own authorized reads each time it is asked. Nothing is stored."""

from qorqut_agentic.behavior.tool_help import text as instruction_text
from dataclasses import replace
from datetime import timedelta
import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, InvocationOptions
from qorqut_operations.application.plans import schema, timestamp, utc_clock
from qorqut_operations.local_time import local_date, shown
from qorqut_operations.records.locate import ScopeReach

# A result is cut by the transport at 40,000 characters, so the page stays below that. Only open Tasks are left out to
# fit, the last of their order first, and never so far that fewer than MIN_TASKS are shown.
PAGE_CHARACTERS = 30000
MIN_TASKS = 10
FINISHED = 8
# How long a failed background job, or a failed run of a shared routine, stays on the page.
FAILED_DAYS = 14
STUCK_AFTER = timedelta(hours=1)
# Open Tasks in the order the page lists them.
GROUPS = ("needs_owner", "blocked", "active", "waiting")
DESCRIPTION = (instruction_text('project-briefing-one-bounded-snapshot-of-a-project-the'))


def compact(value):
    return {key: item for key, item in value.items() if item not in (None, [], {}, "")}


def blocked(task):
    return not task.get("snoozed") and bool(task.get("unresolved_blockers") or task["status"] == "blocked")


def group(task):
    """Where an open Task stands. As in the app, a parked Task does not ask for the owner by being the owner's; a card
    that waits for the owner's answer asks whether the Task is parked or not."""
    if task.get("input_needed") or task["status"] == "needs_input" or (task.get("user_needed") and not task.get("snoozed")):
        return "needs_owner"
    if blocked(task):
        return "blocked"
    return "waiting" if task.get("snoozed") or task["status"] == "waiting" else "active"


def ordered(tasks):
    """By group; inside one by the date the Task wakes or is due (undated last), then the latest changed first."""
    recent = sorted(tasks, key=lambda task: task.get("updated_at") or "", reverse=True)
    dated = sorted(recent, key=lambda task: (task.get("snoozed") and task.get("snoozed_until")) or task.get("due") or "9999")
    return [(name, task) for name in GROUPS for task in dated if group(task) == name]


def line(task, sessions):
    waits = set(task.get("unresolved_blockers") or ())
    return compact({"id": task["id"], "title": task["title"], "status": task["status"],
        "status_line": task.get("status_line"), "next_step": task.get("next_step"),
        "workers": [worker["display_name"] for worker in task.get("workers") or () if worker.get("display_name")],
        "sessions": sessions.get(task["id"]),
        "blocked_by": [{"id": row["id"], "title": row["title"], "status": row["status"]}
                       for row in task.get("blockers") or () if row["id"] in waits],
        "wake": local_date(task["snoozed_until"]) if task.get("snoozed") else None,
        "due": task.get("due")})


def words(when):
    """A schedule's timing in a few words."""
    if when.get("kind") == "once":
        return "once " + str(shown(when.get("at")))
    if when.get("kind") == "interval":
        return f"every {when.get('every')} {when.get('unit')}"
    return " ".join(filter(None, ("cron", when.get("cron"), when.get("timezone"))))


def size(page):
    # As the transport writes it, where a character outside ASCII takes six.
    return len(json.dumps(page, separators=(",", ":"), default=str))


def fit(page, rows, skipped, total):
    """Put the open Tasks on the page. When it would be too long the last ones are left out, and it says how many and how
    to get them."""
    def place(count):
        listed = {"open": total}
        for name, row in rows[:count]:
            listed.setdefault(name, []).append(row)
        page["tasks"] = listed
        page.pop("not_shown", None)
        if count < len(rows):
            page["not_shown"] = {"open_tasks": len(rows) - count,
                                 "how": f"call project_briefing for this Project with skip_tasks={skipped + count}"}
        return size(page) <= PAGE_CHARACTERS
    if place(len(rows)):
        return
    fits, most = min(MIN_TASKS, len(rows)), len(rows) - 1
    while fits < most:
        middle = (fits + most + 1) // 2
        if place(middle):
            fits = middle
        else:
            most = middle - 1
    place(fits)


class ProjectBriefing:
    def __init__(self, application, *, clock=utc_clock):
        self.app, self.clock = application, clock

    def register(self, registry):
        registry.register(OperationDescriptor("project_briefing", schema({"skip_tasks": {"type": "integer", "minimum": 1}}),
            effect_kind="read", supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}), description=DESCRIPTION,
            read=self.read))
        return self

    def read(self, ctx, args, options, uow):
        return _Page(self.app, ctx, uow, self.clock()).build(args.get("skip_tasks", 0))


class _Page:
    def __init__(self, app, ctx, uow, now):
        self.app, self.ctx, self.uow, self.now = app, ctx, uow, now
        self.project_id = ctx.project_id
        # Sessions and schedules are Global records; they are read as the caller would read them there.
        self.at_global = replace(ctx, project_id=None, review_project_id=None)
        self.since = (now - timedelta(days=FAILED_DAYS)).isoformat().replace("+00:00", "Z")
        self.unavailable = {}

    def call(self, name, args=None, *, ctx=None):
        """Run one domain read with the caller's own authorization."""
        ctx = ctx or self.ctx
        descriptor = self.app.registry.get(name)
        arguments = self.app.registry.bind_arguments(name, args or {})
        namespace = self.app.namespace(ctx, descriptor, arguments)
        if namespace == "global":
            ctx = replace(ctx, project_id=None, review_project_id=None)
        self.app.authorize(ctx, descriptor, (), self.uow, namespace=namespace)
        return descriptor.read(ctx, arguments, InvocationOptions(), self.uow)

    def every(self, name, key, args, *, ctx=None):
        """All rows of a paged read."""
        rows, cursor = [], None
        while True:
            found = self.call(name, {**args, **({"cursor": cursor} if cursor else {})}, ctx=ctx)
            rows += found[key]
            cursor = found.get("next_cursor")
            if not cursor:
                return rows

    def allowed(self, name):
        """A direct query of this Project is allowed only to a caller of the equivalent read."""
        self.app.authorize(self.ctx, self.app.registry.get(name), (), self.uow, namespace="project:" + self.project_id)

    def query(self, sql, *values):
        return self.uow.connection.execute(sql, values).fetchall()

    def section(self, name, build):
        """What ``build`` returns; None, and the reason under ``unavailable``, when the caller may not read it."""
        try:
            return build()
        except DomainError as error:
            self.unavailable[name] = error.code
            return None

    def build(self, skip):
        project = self.uow.repository("projects").get(self.project_id, required=True)
        config = project.get("config_json") or {}
        config = json.loads(config) if isinstance(config, str) else config
        page = {"project": compact({"id": project["id"], "name": project["name"] or project["slug"],
                                     "one_liner": config.get("one_liner")}),
                "as_of": shown(timestamp(lambda: self.now))}
        tasks = self.section("tasks", self.open_tasks)
        sessions = self.section("sessions", self.sessions) if tasks else None
        rows = [(name, line(task, sessions or {})) for name, task in ordered(tasks or ())[skip:]]
        listed = {"open": len(tasks)} if tasks is not None else None
        if skip:
            # A continuation carries only the Tasks the earlier page left out.
            page.update(compact({"tasks": listed}))
        else:
            runs = self.section("routines", self.routine_runs) or {}
            own = set()
            sections = {"holds": self.section("holds", self.holds), "tasks": listed,
                "cards": self.section("cards", lambda: self.cards(tasks or ())),
                "recurring": self.section("recurring", lambda: self.recurring(runs, own)),
                "failed": self.failed(runs, own),
                "finished": self.section("finished", self.finished) if tasks is not None else None,
                "subprojects": self.section("subprojects", self.subprojects)}
            page.update(compact(sections))
        if self.unavailable:
            page["unavailable"] = self.unavailable
        page["note"] = (self.app.policy.agent_resolver.require_agentic_view().runtime_instructions().render('project-briefing-evidence'))
        if tasks is not None:
            fit(page, rows, skip, len(tasks))
        return page

    def open_tasks(self, ctx=None):
        """Every open Task of the scope, parked ones included."""
        return self.every("tasks_list", "tasks", {"include_closed": False, "snooze_filter": "all", "limit": 200}, ctx=ctx)

    def sessions(self):
        """The titles of the open sessions that name each Task."""
        found = {}
        for row in self.call("sessions_list", {"state": "active"}, ctx=self.at_global)["sessions"]:
            for identity in row.get("task_ids") or ():
                found.setdefault(identity, []).append(row["title"])
        return found

    def holds(self):
        """The Project's timeline: what holds now, each with its date. Of the progress notes only the latest stands."""
        state = self.call("timeline_get", {"item": {"type": "project", "id": self.project_id,
                                                    "project_id": self.project_id}})["state"]

        def entry(row):
            return compact({"date": local_date(row["created_at"]), "text": row["text"],
                            "blocking": row.get("blocking") or None}) if row else None
        return compact({"goal": entry(state["goal"]), "decisions": [entry(row) for row in state["decisions"]],
                        "facts": [entry(row) for row in state["facts"]], "latest": entry(state["progress"]),
                        "questions": [entry(row) for row in state["questions"]]})

    def cards(self, tasks):
        """Cards waiting for the owner that no open Task row stands for; a report to read is one of them."""
        rows = self.every("signoffs_list", "items", {"states": ["pending"], "limit": 100})
        stood = {request.get("id") for task in tasks for request in task.get("input_requests") or ()}

        def kind(row):
            if row.get("input_kind") == "acknowledge":
                return "report"
            if row["category"] == "input_request":
                return "question"
            return "approval" if row["category"] == "platform_action" else "change"
        return [compact({"id": row["id"], "kind": kind(row), "title": row.get("title")})
                for row in rows if row.get("actionable") and row["id"] not in stood]

    def routine_runs(self):
        """The latest run of each script routine that ran for this Project."""
        self.allowed("schedules_history")
        return {row["routine_id"]: row for row in self.query(
            "SELECT routine_id, namespace, MAX(started_at) AS at, state, json_extract(result_json,'$.definition.name') AS name "
            "FROM routine_runs WHERE project_id=? GROUP BY routine_id", self.project_id)}

    def recurring(self, runs, own):
        """Every schedule, not ended, that belongs to the Project or to one of its Tasks. A schedule that names neither is
        counted and never guessed. ``own`` receives the ids of those listed."""
        rows = [row for status in ("active", "paused")
                for row in self.every("schedules_list", "schedules", {"status": status, "limit": 200}, ctx=self.at_global)]
        mine = {row["id"] for row in self.query("SELECT id FROM tasks WHERE project_id=?", self.project_id)}
        items, unnamed = [], 0
        for row in rows:
            if row.get("paused_reason") == "finished":
                continue
            reminder = row.get("reminder") or {}
            link = reminder.get("linked_item") or {}
            tasks = (row.get("action") or {}).get("task_ids") or []
            named = [identity for identity in tasks if identity in mine]
            if link.get("type") == "task" and link.get("id") in mine and link.get("project_id") in (None, self.project_id):
                named.append(link["id"])
            if (named or self.project_id in (row.get("project_id"), reminder.get("project_id"))
                    or (link.get("type"), link.get("id")) == ("project", self.project_id)):
                own.add(row["id"])
                run = runs.get(row["id"])
                items.append(compact({"id": row["id"], "name": row["name"], "kind": row["kind"], "when": words(row["when"]),
                    "next": shown(row.get("next_at")) if row["status"] == "active" else None,
                    "status": "paused" if row["status"] == "paused" else None,
                    "last_run": f"failed {local_date(run['at'])}" if run and run["state"] == "failed" else None,
                    "task_ids": list(dict.fromkeys(named))}))
            elif row["status"] == "active" and not (row.get("project_id") or reminder.get("project_id") or tasks or link
                                                    or reminder.get("link_available") is False):
                unnamed += 1
        items.sort(key=lambda item: (item.get("status") == "paused", item.get("next") or "9999"))
        return compact({"items": items, "unlinked": f"{unnamed} other active schedules name no Project or Task and are not "
                                                    "shown (schedules_list)" if unnamed else None})

    def jobs(self):
        """Background jobs of this Project that failed lately or are stuck: one line per kind, with how many."""
        self.allowed("jobs_get")
        failed = self.query("SELECT kind, CASE WHEN json_valid(error_json) THEN json_extract(error_json,'$.code') END AS error, "
            "COUNT(*) AS count, MAX(updated_at) AS at, id FROM jobs WHERE state='failed' AND project_id=? AND updated_at>=? "
            "GROUP BY 1, 2 ORDER BY at DESC", self.project_id, self.since)
        stale = (self.now - STUCK_AFTER).isoformat().replace("+00:00", "Z")
        stuck = self.query("SELECT kind, state, COUNT(*) AS count, MIN(updated_at) AS since, id FROM jobs WHERE state IN "
            "('queued','running','applying','cancel_requested') AND project_id=? AND updated_at<? "
            "AND (next_retry_at IS NULL OR next_retry_at<?) GROUP BY kind, state ORDER BY since",
            self.project_id, stale, timestamp(lambda: self.now))
        return compact({
            "jobs": [compact({"kind": row["kind"], "error": row["error"], "count": row["count"], "last": local_date(row["at"]),
                              "job_id": row["id"]}) for row in failed],
            "stuck_jobs": [{"kind": row["kind"], "state": row["state"], "count": row["count"],
                            "since": local_date(row["since"]), "job_id": row["id"]} for row in stuck]})

    def failed(self, runs, own):
        """Failed work of the Project that no other section shows; absent when there is none."""
        shared = [compact({"name": row["name"] or identity, "last_run": local_date(row["at"])})
                  for identity, row in runs.items()
                  if identity not in own and row["namespace"] == "global" and row["state"] == "failed" and row["at"] >= self.since]
        return compact({**(self.section("jobs", self.jobs) or {}), "shared_routines": shared})

    def done(self, project_id, limit):
        return self.query("SELECT id, title, status, latest_completed_at, "
            "json_extract(fields_json,'$.\"$task\".status_line') AS status_line FROM tasks WHERE project_id=? AND status='done' "
            "AND archived=0 AND latest_completed_at IS NOT NULL ORDER BY latest_completed_at DESC, id LIMIT ?", project_id, limit)

    def finished(self):
        rows = self.done(self.project_id, FINISHED)
        if not rows:
            return None
        total = self.query("SELECT COUNT(*) FROM tasks WHERE project_id=? AND status='done' AND archived=0", self.project_id)[0][0]
        return compact({"total": total,
            "latest": [compact({"id": row["id"], "title": row["title"], "status": row["status"],
                                "date": local_date(row["latest_completed_at"]), "status_line": row["status_line"]})
                       for row in rows],
            "more": 'tasks_list(statuses=["done"])' if total > len(rows) else None})

    def subprojects(self):
        """One line for each Project below this one whose Tasks the caller may list. The others are not named."""
        rows = self.query("WITH RECURSIVE below(id) AS (SELECT id FROM projects WHERE parent_id=? AND archived_at IS NULL "
            "UNION SELECT p.id FROM projects p JOIN below ON p.parent_id=below.id WHERE p.archived_at IS NULL) "
            "SELECT p.id, p.name, p.slug FROM below JOIN projects p ON p.id=below.id ORDER BY p.name, p.id", self.project_id)
        # An owner session stays in its Project, as in a Task search.
        if not rows or self.ctx.owner_session_project_id is not None:
            return None
        reach = ScopeReach(self.app, self.ctx, self.uow, "tasks_list")
        lines = []
        for row in rows:
            if not reach.can_read(row["id"]):
                continue
            tasks = self.open_tasks(replace(self.ctx, project_id=row["id"], review_project_id=row["id"]))
            last = next(iter(self.done(row["id"], 1)), None)
            lines.append(compact({"id": row["id"], "name": row["name"] or row["slug"], "open": len(tasks),
                "blocked": sum(map(blocked, tasks)) or None,
                "needs_owner": sum(group(task) == "needs_owner" for task in tasks) or None,
                "latest_finished": {"title": last["title"], "date": local_date(last["latest_completed_at"])} if last else None}))
        return lines
