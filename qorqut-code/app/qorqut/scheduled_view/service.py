"""Grouping and assembly for the read-only Scheduled view."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .broadcasts import read_broadcasts
from .common import (
    ENDED_WINDOW,
    HISTORY_LIMIT,
    UPCOMING_WINDOW,
    load_principals,
    load_projects,
    operational_timezone_name,
    parse_utc,
    stamp_utc,
)
from .reminders import read_reminders
from .routines import read_routines
from .sends import read_sends
from .system import read_system
from .tasks import read_tasks
from .workflows import read_workflows


def _in_upcoming(next_dt: datetime | None, now: datetime) -> bool:
    return next_dt is not None and next_dt <= now + UPCOMING_WINDOW


def _in_later(next_dt: datetime | None, now: datetime) -> bool:
    return next_dt is not None and next_dt > now + UPCOMING_WINDOW


def _in_ended(ended_dt: datetime | None, now: datetime) -> bool:
    return ended_dt is not None and ended_dt >= now - ENDED_WINDOW


def _sort_by_next_at(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(item: dict[str, Any]):
        dt = parse_utc(item.get("next_at"))
        return (dt.timestamp() if dt is not None else float("inf"), item.get("kind", ""), item.get("id", ""))

    return sorted(items, key=key)


def _sort_due_now(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(item: dict[str, Any]):
        raw = item.get("when_raw") or {}
        dt = parse_utc(raw.get("due_at") or item.get("next_at"))
        return (dt.timestamp() if dt is not None else float("inf"), item.get("kind", ""), item.get("id", ""))

    return sorted(items, key=key)


def _sort_by_ended_at(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(item: dict[str, Any]):
        dt = parse_utc(item.get("ended_at"))
        return (-(dt.timestamp() if dt is not None else 0.0), item.get("kind", ""), item.get("id", ""))

    return sorted(items, key=key)


def _collect_facets(groups: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, str]]]:
    agents: dict[str, str] = {}
    projects: dict[str, dict[str, str]] = {}
    kinds: set[str] = set()
    for entries in groups.values():
        for entry in entries:
            kind = entry.get("kind")
            if kind:
                kinds.add(kind)
            for who in entry.get("who") or []:
                if who.get("id") and who.get("name"):
                    agents[who["id"]] = who["name"]
            proj = entry.get("project")
            if proj and proj.get("id"):
                projects[proj["id"]] = {"id": proj["id"], "slug": proj.get("slug") or proj["id"], "name": proj.get("name") or proj["id"]}
    return {
        "agents": sorted(({"id": k, "name": v} for k, v in agents.items()), key=lambda x: x["name"].lower()),
        "projects": sorted(projects.values(), key=lambda x: x["name"].lower()),
        "kinds": sorted(kinds),
    }


def build_scheduled_view(
    uow,
    *,
    now: datetime | None = None,
    operational_timezone: str | None = None,
    runtime_directory: Path | str | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build the complete read-only Scheduled payload from one read unit of work."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    op_tz = operational_timezone_name(operational_timezone)
    connection = uow.connection
    principals = load_principals(connection)
    projects = load_projects(connection)

    wf_items, wf_history = read_workflows(
        connection, now=current, operational_tz=op_tz, principals=principals, projects=projects
    )
    bc_items, bc_history = read_broadcasts(
        connection, now=current, principals=principals, projects=projects
    )
    rem_items, rem_history = read_reminders(
        connection,
        now=current,
        principals=principals,
        projects=projects,
        runtime_directory=runtime_directory,
    )
    rt_items, rt_history = read_routines(
        connection, now=current, principals=principals, projects=projects
    )
    snooze_items, due_date_items, wake_history = read_tasks(
        connection,
        now=current,
        operational_tz=op_tz,
        principals=principals,
        projects=projects,
    )
    sys_items, sys_history = read_system(
        connection,
        now=current,
        operational_tz=op_tz,
        principals=principals,
        environ=environ,
    )

    due_now: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []
    recurring: list[dict[str, Any]] = []
    ended: list[dict[str, Any]] = []
    system: list[dict[str, Any]] = list(sys_items)

    for item in wf_items:
        when_kind = item["when_raw"].get("kind")
        status = item["status"]
        if status == "ended":
            if _in_ended(parse_utc(item.get("ended_at")), current):
                ended.append(item)
            continue
        if when_kind in ("cron", "interval"):
            recurring.append(item)
        next_dt = parse_utc(item["next_at"])
        if when_kind == "once":
            if _in_upcoming(next_dt, current):
                upcoming.append(item)
            elif _in_later(next_dt, current):
                later.append(item)
        elif status == "active" and _in_upcoming(next_dt, current):
            upcoming.append(item)

    for item in bc_items:
        when_kind = item["when_raw"].get("kind")
        status = item["status"]
        if status in ("cancelled", "ended"):
            if _in_ended(parse_utc(item.get("ended_at")), current):
                ended.append(item)
            continue
        if when_kind in ("interval", "cron"):
            recurring.append(item)
        next_dt = parse_utc(item["next_at"])
        if status == "active" or (status == "paused" and when_kind == "once"):
            if _in_upcoming(next_dt, current):
                upcoming.append(item)
            elif when_kind == "once" and _in_later(next_dt, current):
                later.append(item)

    for item in rem_items:
        status = item["status"]
        is_recurring = item["when_raw"].get("kind") == "cron"
        if status == "due":
            due_now.append(item)
        if status in ("scheduled", "due"):
            if is_recurring:
                recurring.append(item)
            next_dt = parse_utc(item["next_at"])
            if _in_upcoming(next_dt, current):
                upcoming.append(item)
            elif not is_recurring and _in_later(next_dt, current):
                later.append(item)
        elif status == "paused":
            # A paused reminder (new with the engine) stays listed with its repeats; it has no next time while paused.
            if is_recurring:
                recurring.append(item)
        elif status in ("dismissed", "cancelled"):
            if _in_ended(parse_utc(item.get("ended_at")), current):
                ended.append(item)

        # System also surfaces browser cleanups and calendar alerts (collapsed in the UI).
        if item.get("system_kind") == "browser_cleanup":
            if status in ("scheduled", "due") or _in_ended(parse_utc(item.get("ended_at")), current):
                system.append(item)
        elif item.get("system_kind") == "calendar_alert":
            if status in ("scheduled", "due") or _in_ended(parse_utc(item.get("ended_at")), current):
                system.append(item)

    for item in rt_items:
        if item["status"] in ("retired", "ended"):
            if _in_ended(parse_utc(item.get("ended_at")), current):
                ended.append(item)
            continue
        recurring.append(item)
        next_dt = parse_utc(item["next_at"])
        if item["status"] == "active" and not item["archived_project"] and _in_upcoming(next_dt, current):
            upcoming.append(item)

    for item in [*snooze_items, *read_sends(connection, now=current, principals=principals)]:
        next_dt = parse_utc(item["next_at"])
        if _in_upcoming(next_dt, current):
            upcoming.append(item)
        elif _in_later(next_dt, current):
            later.append(item)

    for item in sys_items:
        next_dt = parse_utc(item["next_at"])
        if item["status"] == "active" and _in_upcoming(next_dt, current):
            upcoming.append(item)

    all_history = [*wf_history, *bc_history, *rem_history, *rt_history, *wake_history, *sys_history]
    all_history.sort(
        key=lambda row: (-(parse_utc(row.get("fired_at")).timestamp() if parse_utc(row.get("fired_at")) else 0.0), row.get("kind", ""), row.get("id", ""))
    )
    history = all_history[:HISTORY_LIMIT]

    groups = {
        "due_now": _sort_due_now(due_now),
        "upcoming": _sort_by_next_at(upcoming),
        "later": _sort_by_next_at(later),
        "recurring": sorted(recurring, key=lambda item: (item["kind"], (item["name"] or "").lower(), item["id"])),
        "ended": _sort_by_ended_at(ended),
        "due_dates": due_date_items,
        "system": system,
        "history": history,
    }
    return {
        "generated_at": stamp_utc(current),
        "operational_timezone": op_tz,
        "groups": groups,
        "facets": _collect_facets(groups),
    }


def scheduled_view(runtime, *, now: datetime | None = None, environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Read-only entrypoint called by ``GET /api/root/scheduled``."""
    runtime_dir = getattr(getattr(runtime, "paths", None), "runtime", None)
    with runtime.database.read() as uow:
        return build_scheduled_view(uow, now=now, runtime_directory=runtime_dir, environ=environ)
