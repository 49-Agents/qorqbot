"""Adapter for unified session schedules (``schedules`` + ``schedule_firings``) and the sessions they started."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from qorqut.schedules.timing import (
    interval_period,
    next_non_fold_slot,
    parse_instant,
    stamp as timing_stamp,
)
from qorqut_operations.background.schedule import RoutineError

from .common import (
    HISTORY_LIMIT,
    NEXT_TIMES_LIMIT,
    describe_cron,
    describe_interval,
    json_dict,
    last_firing,
    make_history,
    make_item,
    principal_name,
    principal_ref,
    project_ref,
    restamp,
    scope_of,
    table_exists,
)

SESSION_COLUMNS = {
    "run_workflow_ref": "se.workflow_ref",
    "run_description": "se.title",
    "run_type": "se.type",
    "run_state": "se.state",
    "run_at": "coalesce(nullif(se.ended_at, ''), nullif(se.started_at, ''), nullif(se.created_at, ''))",
    "run_summary": "(SELECT u.text FROM session_updates u WHERE u.session_id = se.id ORDER BY u.created_at DESC, u.id DESC LIMIT 1)",
}


def _type_ref(agent_type) -> dict[str, Any]:
    """The "who" of a session schedule: the agent type its sessions run as."""
    name = str(agent_type or "general")
    return {"id": name, "name": name, "kind": "agent_type"}


def _brief_line(brief) -> str:
    text = " ".join(str(brief or "").split())
    return text[:120] + ("…" if len(text) > 120 else "")


def _describe_when(when: dict[str, Any]) -> str:
    kind = when.get("kind")
    if kind == "cron":
        return describe_cron(str(when.get("cron") or ""))
    if kind == "interval":
        try:
            return describe_interval(int(interval_period(when).total_seconds()))
        except RoutineError:
            return "Interval"
    return "Once" if kind == "once" else "Scheduled"


def _instant(raw) -> datetime | None:
    try:
        return parse_instant(raw) if raw else None
    except RoutineError:
        return None


def _first_interval_slot(when: dict[str, Any], period: timedelta, now: datetime) -> datetime | None:
    """The next step after ``now``, counted from the schedule's start when it has one."""
    if not when.get("at"):
        return now + period
    anchor = _instant(when["at"])
    if anchor is None or anchor > now:
        return anchor
    return anchor + ((now - anchor) // period + 1) * period


def _workflow_next_times(row, when: dict[str, Any], now: datetime, fallback_tz: str) -> list[str]:
    kind = when.get("kind")
    first = _instant(row["next_at"])
    if row["status"] == "ended":
        return []
    if kind == "once":
        at = first if row["next_at"] else _instant(when.get("at"))
        return [timing_stamp(at)] if at else []
    if row["status"] != "active":
        return []

    limit = NEXT_TIMES_LIMIT
    if isinstance(when.get("max_occurrences"), int):
        limit = min(limit, when["max_occurrences"] - (row["occurrence_count"] or 0))
    if limit <= 0:
        return []

    if kind == "cron":
        cron = str(when.get("cron") or "")
        tz_name = str(when.get("timezone") or fallback_tz or "UTC")
        slots = [first] if first else []
        try:
            while len(slots) < limit:
                slots.append(next_non_fold_slot(cron, max(now, slots[-1]) if slots else now, tz_name))
        except RoutineError:
            pass
    elif kind == "interval":
        try:
            period = interval_period(when)
        except RoutineError:
            return []
        first = first or _first_interval_slot(when, period, now)
        slots = [first + step * period for step in range(limit)] if first else []
    else:
        slots = []
    return [timing_stamp(slot) for slot in slots]


def _resolve_approval(
    connection, approval_raw: Any, principals: dict[str, dict[str, Any]]
) -> tuple[str | None, dict[str, Any] | None]:
    approval = json_dict(approval_raw)
    if not approval:
        return None, None
    by_id = approval.get("approved_by") or approval.get("by")
    approved_at = approval.get("approved_at")
    signoff_id = approval.get("signoff_id")
    if not by_id and signoff_id and table_exists(connection, "signoffs"):
        signoff = connection.execute(
            "SELECT decision_json, applied_at FROM signoffs WHERE id=?", (signoff_id,)
        ).fetchone()
        if signoff is not None:
            decision = json_dict(signoff["decision_json"])
            by_id = decision.get("by")
            approved_at = approved_at or decision.get("at") or signoff["applied_at"]

    approved_by = principal_name(principals, by_id, fallback=by_id) if isinstance(by_id, str) and by_id else None
    return approved_by, {"signoff_id": signoff_id, "approved_at": restamp(approved_at), "by": approved_by}


def _session_firings(connection) -> list:
    """Every firing of a session schedule with the session it started, newest first."""
    if not (table_exists(connection, "schedule_firings") and table_exists(connection, "schedules")):
        return []
    has_sessions = table_exists(connection, "sessions") and table_exists(connection, "session_updates")
    session = ", ".join(f"{column if has_sessions else 'NULL'} AS {name}" for name, column in SESSION_COLUMNS.items())
    join = "LEFT JOIN sessions se ON se.id = json_extract(f.produced_ref_json, '$.session_id') " if has_sessions else ""
    return connection.execute(
        "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, "
        f"s.name AS schedule_name, s.scope, s.project_id, s.action_ref_json, {session} "
        "FROM schedule_firings f "
        f"JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' {join}"
        "ORDER BY f.fired_at DESC, f.id DESC"
    ).fetchall()


def _started_session(firing) -> bool:
    return firing["claim_outcome"] == "claimed" and firing["run_state"] is not None


def _outcome(firing) -> str:
    return f"claimed ({firing['run_state']})" if _started_session(firing) else firing["claim_outcome"]


def _run_fields(run) -> dict[str, Any]:
    """A pre-migration workflow run as a last firing."""
    result = json_dict(run["result_json"])
    at = restamp(run["finished_at"] or run["started_at"] or run["queued_at"])
    return last_firing(at, run["state"], result.get("summary") or result.get("reason"))


def _last_firings(connection, firings) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in firings:
        if row["schedule_id"] in latest:
            continue
        at, summary = row["fired_at"], row["detail"]
        if _started_session(row):
            at, summary = row["run_at"] or at, row["run_summary"] or summary
        latest[row["schedule_id"]] = last_firing(restamp(at), _outcome(row), summary)
    if table_exists(connection, "workflow_runs"):
        for run in connection.execute(
            "SELECT schedule_id, state, queued_at, started_at, finished_at, result_json "
            "FROM workflow_runs WHERE schedule_id IS NOT NULL ORDER BY queued_at DESC, id DESC"
        ).fetchall():
            if run["schedule_id"] not in latest:
                latest[run["schedule_id"]] = _run_fields(run)
    return latest


def _linked_tasks(connection, task_ids) -> list[dict[str, Any]]:
    """The Tasks a session schedule is linked to. The page is the owner's, who reads every Task."""
    shown = []
    for task_id in task_ids or ():
        task = connection.execute("SELECT title, status, archived FROM tasks WHERE id=?", (task_id,)).fetchone()
        shown.append({"id": task_id} if task is None else
                     {"id": task_id, "title": task["title"], "status": "archived" if task["archived"] else task["status"]})
    return shown


def _schedule_item(connection, row, now: datetime, operational_tz: str, principals, projects, latest) -> dict[str, Any]:
    when, action = json_dict(row["when_json"]), json_dict(row["action_ref_json"])
    workflow = str(action.get("workflow") or _brief_line(action.get("brief")) or row["name"] or row["id"])
    tz_name = when.get("timezone") or operational_tz or "UTC"
    tasks = _linked_tasks(connection, action.get("task_ids"))
    return make_item(
        id=row["id"],
        kind="session",
        name=row["name"] or workflow,
        text=workflow,
        who=[_type_ref(action.get("type"))],
        scope=scope_of(row),
        project=project_ref(projects, row["project_id"]),
        when_words=_describe_when(when),
        when_raw={
            **when,
            "workflow_ref": action.get("workflow"),
            "brief": action.get("brief"),
            "type": action.get("type") or "general",
            "model": action.get("model"),
            "toolkits": action.get("toolkits") or [],
            "arguments": action.get("arguments") or {},
            **({"tasks": tasks} if tasks else {}),
            "last_slot": row["last_slot"],
            "occurrence_count": row["occurrence_count"],
            "updated_by": principal_name(principals, row["updated_by"]) if row["updated_by"] else None,
            "paused_by": principal_name(principals, row["paused_by"]) if row["paused_by"] else None,
        },
        timezone=tz_name,
        next_times=_workflow_next_times(row, when, now, tz_name),
        status=row["status"],
        status_reason=row["paused_reason"],
        created_by=principal_name(principals, row["created_by"]),
        created_by_id=row["created_by"],
        approval=_resolve_approval(connection, row["approval_json"], principals)[1],
        last_firing=latest.get(row["id"]),
        ended_at=restamp(row["updated_at"]) if row["status"] == "ended" else None,
    )


def _runs_before_schedules(connection) -> list:
    """The scheduled workflow runs that no firing row names, newest first."""
    if not table_exists(connection, "workflow_runs"):
        return []
    named = (
        "AND NOT EXISTS (SELECT 1 FROM schedule_firings f "
        "WHERE json_extract(f.produced_ref_json, '$.workflow_run_id') = workflow_runs.id) "
    ) if table_exists(connection, "schedule_firings") else ""
    return connection.execute(
        "SELECT id, workflow_ref, description, agent_id, state, schedule_id, queued_at, started_at, finished_at, result_json "
        f"FROM workflow_runs WHERE (requested_kind='schedule' OR schedule_id IS NOT NULL) {named}"
        "ORDER BY queued_at DESC, id DESC LIMIT ?",
        (HISTORY_LIMIT,),
    ).fetchall()


def read_workflows(
    connection,
    *,
    now: datetime,
    operational_tz: str,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (schedule_items, history_items) for unified workflow schedules, firings and pre-migration runs."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    projects = projects or {}
    firings = _session_firings(connection)

    if table_exists(connection, "schedules"):
        latest = _last_firings(connection, firings)
        rows = connection.execute(
            "SELECT id, scope, project_id, name, created_by, updated_by, updated_at, when_json, occurrence_count, next_at, "
            "last_slot, action_ref_json, status, paused_reason, paused_by, approval_json "
            "FROM schedules WHERE action_kind='session' ORDER BY created_at, id"
        ).fetchall()
        items = [_schedule_item(connection, row, now, operational_tz, principals, projects, latest) for row in rows]

    for row in firings[:HISTORY_LIMIT]:
        action = json_dict(row["action_ref_json"])
        history.append(
            make_history(
                id=row["id"],
                kind="session",
                schedule_id=row["schedule_id"],
                name=row["schedule_name"] or row["run_workflow_ref"] or action.get("workflow") or row["schedule_id"],
                who=[_type_ref(row["run_type"] or action.get("type"))],
                scope=scope_of(row),
                project=project_ref(projects, row["project_id"]),
                fired_at=restamp(row["fired_at"]) or row["fired_at"],
                slot=restamp(row["slot"]),
                outcome=_outcome(row),
                summary=row["run_summary"] or row["detail"] or row["run_description"] or None,
            )
        )

    names = {item["id"]: item["name"] for item in items}
    for row in _runs_before_schedules(connection):
        run = _run_fields(row)
        agent = principal_ref(principals, row["agent_id"])
        history.append(
            make_history(
                id=row["id"],
                kind="session",
                schedule_id=row["schedule_id"],
                name=names.get(row["schedule_id"], row["workflow_ref"]),
                who=[agent] if agent else [],
                scope="global",
                project=None,
                fired_at=run["at"] or row["queued_at"],
                slot=restamp(row["queued_at"]),
                outcome=run["outcome"],
                summary=run["summary"] or row["description"] or None,
            )
        )

    return items, history
