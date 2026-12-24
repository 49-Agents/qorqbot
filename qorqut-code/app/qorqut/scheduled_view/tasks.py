"""Adapter for tasks (future snoozes and future due dates) and task_snooze_wakes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from qorqut_operations.background.schedule import zone

from .common import (
    HISTORY_LIMIT,
    json_loads_safe,
    make_history,
    make_item,
    parse_utc,
    principal_name,
    principal_ref,
    project_ref,
    stamp_utc,
    table_exists,
)


def _load_task_assignees(connection) -> dict[tuple[str | None, str], list[str]]:
    if not table_exists(connection, "relationships"):
        return {}
    rows = connection.execute(
        "SELECT project_id, from_id, to_id FROM relationships "
        "WHERE from_type='task' AND role='assigned_to' ORDER BY rowid"
    ).fetchall()
    assigned: dict[tuple[str | None, str], list[str]] = {}
    for row in rows:
        key = (row["project_id"], row["from_id"])
        assigned.setdefault(key, []).append(row["to_id"])
    return assigned


def _task_who(
    task,
    assigned: dict[tuple[str | None, str], list[str]],
    principals: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    key = (task["project_id"], task["id"])
    base = assigned.get(key) or ([task["created_by"]] if task["created_by"] else [])
    workers = json_loads_safe(task["worker_ids_json"], [])
    if not isinstance(workers, list):
        workers = []
    seen = set()
    who = []
    for pid in [*base, *workers]:
        if isinstance(pid, str) and pid and pid not in seen:
            seen.add(pid)
            ref = principal_ref(principals, pid)
            if ref:
                who.append(ref)
    return who


def _last_wakes(connection) -> dict[tuple[str | None, str], dict[str, Any]]:
    if not table_exists(connection, "task_snooze_wakes"):
        return {}
    rows = connection.execute(
        "SELECT project_id, task_id, snooze_generation, snoozed_until, created_at "
        "FROM task_snooze_wakes ORDER BY created_at DESC, snooze_generation DESC"
    ).fetchall()
    latest: dict[tuple[str | None, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["project_id"], row["task_id"])
        if key in latest:
            continue
        latest[key] = {
            "at": stamp_utc(parse_utc(row["created_at"])),
            "outcome": "woken",
            "summary": f"Generation {row['snooze_generation']}",
            "cost_usd": None,
        }
    return latest


def read_tasks(
    connection,
    *,
    now: datetime,
    operational_tz: str,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (snooze_items, due_date_items, wake_history_items)."""
    snoozes: list[dict[str, Any]] = []
    due_dates: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    if table_exists(connection, "tasks"):
        assigned = _load_task_assignees(connection)
        wakes = _last_wakes(connection)
        today_local = now.astimezone(zone(operational_tz)).date().isoformat()
        rows = connection.execute(
            "SELECT project_id, id, title, status, due, worker_ids_json, archived, created_by, "
            "snoozed_until, snooze_generation, created_at, updated_at "
            "FROM tasks WHERE archived=0 AND status NOT IN ('done','cancelled') "
            "AND (snoozed_until IS NOT NULL OR due IS NOT NULL) ORDER BY id"
        ).fetchall()
        for row in rows:
            proj = project_ref(projects, row["project_id"])
            who = _task_who(row, assigned, principals)
            created_by = principal_name(principals, row["created_by"])
            scope = "project" if row["project_id"] else "global"

            snooze_dt = parse_utc(row["snoozed_until"])
            if snooze_dt is not None and snooze_dt > now:
                snooze_iso = stamp_utc(snooze_dt)
                snoozes.append(
                    make_item(
                        id=row["id"],
                        kind="task_snooze",
                        name=row["title"],
                        text=row["title"],
                        who=who,
                        scope=scope,
                        project=proj,
                        when_words="Wakes up at scheduled time",
                        when_raw={
                            "kind": "snooze",
                            "snoozed_until": row["snoozed_until"],
                            "snooze_generation": row["snooze_generation"],
                        },
                        timezone=operational_tz,
                        next_at=snooze_iso,
                        next_times=[snooze_iso] if snooze_iso else [],
                        status="snoozed",
                        status_reason=row["status"],
                        created_by=created_by,
                        created_by_id=row["created_by"],
                        approved_by=None,
                        approval=None,
                        last_firing=wakes.get((row["project_id"], row["id"])),
                        archived_project=bool(proj and proj.get("archived")),
                    )
                )

            due_val = row["due"]
            if isinstance(due_val, str) and due_val > today_local:
                due_dates.append(
                    make_item(
                        id=row["id"],
                        kind="task_due",
                        name=row["title"],
                        text=row["title"],
                        who=who,
                        scope=scope,
                        project=proj,
                        when_words=f"Due {due_val}",
                        when_raw={"kind": "due_date", "due": due_val},
                        timezone=None,
                        next_at=due_val,
                        next_times=[],
                        status=row["status"],
                        created_by=created_by,
                        created_by_id=row["created_by"],
                        approved_by=None,
                        approval=None,
                        last_firing=None,
                        archived_project=bool(proj and proj.get("archived")),
                    )
                )

    if table_exists(connection, "task_snooze_wakes"):
        assigned = assigned if table_exists(connection, "tasks") else _load_task_assignees(connection)
        rows = connection.execute(
            "SELECT w.project_id, w.task_id AS id, w.snooze_generation, w.snoozed_until, w.created_at, "
            "t.title, t.created_by, t.worker_ids_json "
            "FROM task_snooze_wakes w LEFT JOIN tasks t ON t.project_id IS w.project_id AND t.id=w.task_id "
            "ORDER BY w.created_at DESC, w.snooze_generation DESC LIMIT ?",
            (HISTORY_LIMIT,),
        ).fetchall()
        for row in rows:
            proj = project_ref(projects, row["project_id"])
            if row["title"] is not None:
                who = _task_who(row, assigned, principals)
            else:
                who = []
            fired_dt = parse_utc(row["created_at"])
            history.append(
                make_history(
                    id=f"{row['project_id'] or 'global'}:{row['id']}:{row['snooze_generation']}",
                    kind="task_snooze",
                    schedule_id=row["id"],
                    name=row["title"] or row["id"],
                    who=who,
                    scope="project" if row["project_id"] else "global",
                    project=proj,
                    fired_at=stamp_utc(fired_dt) or row["created_at"],
                    slot=stamp_utc(parse_utc(row["snoozed_until"])),
                    outcome="woken",
                    summary=f"Generation {row['snooze_generation']}",
                )
            )

    due_dates.sort(key=lambda item: (item["next_at"] or "", item["id"]))
    return snoozes, due_dates, history
