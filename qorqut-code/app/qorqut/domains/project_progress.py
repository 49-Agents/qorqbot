from dataclasses import replace
from datetime import datetime, timedelta

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations import local_time
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.projects.summary import (global_action_counts, global_task_completions, project_action_counts,
                                                project_task_completions)
from qorqut_operations.signoffs.inputs import ACKNOWLEDGE_SQL
from qorqut_operations.tasks import TaskOperations

from .tasks import ACTIVE_SQL

KEYS = ("tasks_done", "actions", "signoffs_approved")


def require_owner(ctx, uow, refusal):
    owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    if ctx.principal_kind != "human" or not owner or owner[0] != ctx.principal_id:
        raise DomainError("forbidden", refusal)


def _dates(clock, days):
    """The last ``days`` calendar days of the installation's time zone, oldest first."""
    today = local_time.today(clock)
    return [(today - timedelta(days=back)).isoformat() for back in reversed(range(days))]


def _date(value):
    """The local day of a stored UTC instant; None for an undated one."""
    return local_time.local_date(value) if isinstance(value, str) else None


class ProjectProgress:
    def __init__(self, *, clock=utc_clock):
        self.clock = clock

    def register(self, registry):
        everywhere = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context")
        for name, arguments, help_text, read, more in (
                ("dashboard_summary_get", {}, "dashboard-summary-owner-project-counts-and-fourteen-daily-installation", self.read_summary,
                 {**everywhere, "exposure": frozenset({"dashboard"})}),
                ("project_progress_get", {"days": {"enum": [30, 90, 365]}}, "project-progress-owner-read-all-time-recorded-totals-and",
                 self.read, {}),
                ("global_progress_get", {"days": {"enum": [30, 120, 365]}},
                 "project-progress-owner-daily-installation-local-counts-across-authorized", self.read_global, everywhere)):
            registry.register(OperationDescriptor(name, schema(arguments), effect_kind="read", supports_signoff=False,
                                                  description=instruction_text(help_text), read=read, **more))

    def read_summary(self, ctx, args, opts, uow):
        require_owner(ctx, uow, "Dashboard summary requires the installation owner")
        now = self.clock()
        now = datetime.fromisoformat(now.replace("Z", "+00:00")) if isinstance(now, str) else now
        as_of, dates, items = timestamp(lambda: now), _dates(lambda: now, 14), []
        for project, slug in uow.connection.execute("SELECT id,slug FROM projects WHERE archived_at IS NULL ORDER BY slug").fetchall():
            config, _ = TaskOperations.configuration(replace(ctx, project_id=project), uow)
            states = [state["name"] for state in config["states"] if state["kind"] != "closed"]
            tasks, = uow.connection.execute(
                f"SELECT COUNT(*) FROM tasks t WHERE t.project_id=? AND t.archived=0 AND {ACTIVE_SQL} "
                f"AND t.status IN ({','.join('?' * len(states))}) AND EXISTS (SELECT 1 FROM relationships r WHERE "
                "r.project_id=t.project_id AND r.from_type='task' AND r.from_id=t.id AND r.role='assigned_to' AND r.to_id=?)",
                (project, as_of, *states, ctx.principal_id)).fetchone()
            pending, requests, to_read = uow.connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(s.category='platform_action'),0),"
                f"COALESCE(SUM({ACKNOWLEDGE_SQL}),0) FROM signoffs s "
                "WHERE s.review_project_id=? AND s.state='pending' AND s.superseded_by_id IS NULL", (project,)).fetchone()
            activity = {day: count for day, count in uow.connection.execute(
                "SELECT a.occurred_date,COUNT(DISTINCT a.id) FROM action_logs a JOIN action_projects m ON m.action_id=a.id "
                "WHERE m.project_id=? AND a.occurred_date BETWEEN ? AND ? AND a.occurred_at<=? GROUP BY a.occurred_date",
                (project, dates[0], dates[-1], as_of))}
            items.append({"project_id": project, "slug": slug, "tasks": tasks, "signoffs": pending - to_read, "to_read": to_read,
                          "requests": requests, "activity": [{"date": date, "count": activity.get(date, 0)} for date in dates]})
        return {"items": items, "as_of": as_of, "timezone": local_time.current_timezone()}

    def read_global(self, ctx, args, opts, uow):
        require_owner(ctx, uow, "Global progress requires the owner")
        days = args.get("days", 30)
        projects = [row[0] for row in uow.connection.execute("SELECT id FROM projects WHERE archived_at IS NULL")]
        series = {date: dict.fromkeys(("tasks_done", "inbox_messages", "learnings_accepted", "actions"), 0)
                  for date in _dates(self.clock, days)}
        reachable = {None, *projects}
        for project in projects:
            for row in self.read(replace(ctx, project_id=project), {"days": days}, opts, uow)["series"]:
                if row["date"] in series:
                    series[row["date"]]["tasks_done"] += row["tasks_done"]

        def count(key, value):
            if (date := _date(value)) in series:
                series[date][key] += 1

        global_task_completions(uow, count)
        # One count per recipient. The owner's private conversations are no inbox traffic.
        for key, sql in (
                ("inbox_messages", "SELECT e.project_id,e.created_at FROM inbox_deliveries d JOIN agent_profiles a "
                                   "ON a.agent_id=d.agent_id JOIN inbox_events e ON e.id=d.event_id "
                                   "WHERE e.source_type<>'owner_conversations'"),
                ("learnings_accepted", "SELECT project_id,MIN(created_at) FROM learning_history "
                                       "WHERE json_extract(after_json,'$.state')='accepted' GROUP BY project_id,candidate_id")):
            for project, at in uow.connection.execute(sql):
                if project in reachable:
                    count(key, at)
        global_action_counts(uow, series)
        return {"series": [{"date": date, **values} for date, values in series.items()],
                "timezone": local_time.current_timezone(), "days": len(series)}

    def read(self, ctx, args, opts, uow):
        if ctx.principal_kind != "human" or not owner_may_act(uow.connection, ctx.principal_id, ctx.project_id):
            raise DomainError("forbidden", "Project progress requires its owner")
        days, totals, undated = args.get("days", 30), dict.fromkeys(KEYS, 0), dict.fromkeys(KEYS, 0)
        series = {date: dict.fromkeys(KEYS, 0) for date in _dates(self.clock, days)}

        def count(key, value, n=1):
            totals[key] += n
            date = _date(value)
            if not date:
                undated[key] += n
            elif date in series:
                series[date][key] += n

        project_task_completions(uow, ctx.project_id, count)
        project_action_counts(uow, ctx.project_id, totals, undated, series)
        for at, in uow.connection.execute("SELECT json_extract(decision_json,'$.at') FROM signoffs WHERE review_project_id=? "
                                          "AND json_extract(decision_json,'$.kind')='approve'", (ctx.project_id,)):
            count("signoffs_approved", at)
        return {"totals": totals, "undated": undated, "series": [{"date": date, **values} for date, values in series.items()],
                "timezone": local_time.current_timezone(), "days": days,
                "coverage": "Recorded history only. Tasks count once on first entering done, excluding dropped tasks. Older "
                            "completion dates may be unknown."}
