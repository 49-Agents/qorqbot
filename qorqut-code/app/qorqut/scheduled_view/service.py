from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .broadcasts import read_broadcasts, read_reminders
from .common import (
    ENDED_WINDOW, HISTORY_LIMIT, UPCOMING_WINDOW, load_principals, load_projects, operational_timezone_name,
    parse_utc, stamp_utc)
from .routines import read_routines, read_system
from .sends import read_sends
from .workflows import read_tasks, read_workflows


def _seconds(value, missing=float('inf')):
    moment = parse_utc(value)
    return missing if moment is None else moment.timestamp()


def _ordered(entries, first):
    return sorted(entries, key=lambda entry: (first(entry), entry.get('kind', ''), entry.get('id', '')))


def _facets(groups):
    agents, projects, kinds = {}, {}, set()
    for entry in (entry for entries in groups.values() for entry in entries):
        if entry.get('kind'):
            kinds.add(entry['kind'])
        for who in entry.get('who') or []:
            if who.get('id') and who.get('name'):
                agents[who['id']] = who['name']
        project = entry.get('project')
        if project and project.get('id'):
            identity = project['id']
            projects[identity] = {'id': identity, 'slug': project.get('slug') or identity,
                                  'name': project.get('name') or identity}

    def by_name(values):
        return sorted(values, key=lambda value: value['name'].lower())

    return {'agents': by_name({'id': key, 'name': name} for key, name in agents.items()),
            'projects': by_name(projects.values()), 'kinds': sorted(kinds)}


def build_scheduled_view(uow, *, now: datetime | None = None, operational_timezone: str | None = None,
                         runtime_directory: Path | str | None = None,
                         environ: dict[str, str] | None = None) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz_name = operational_timezone_name(operational_timezone)
    connection = uow.connection
    principals = load_principals(connection)
    shared = {'now': now, 'principals': principals}
    scoped = {**shared, 'projects': load_projects(connection)}
    sessions, session_history = read_workflows(connection, operational_tz=tz_name, **scoped)
    broadcasts, broadcast_history = read_broadcasts(connection, **scoped)
    reminders, reminder_history = read_reminders(connection, runtime_directory=runtime_directory, **scoped)
    routines, routine_history = read_routines(connection, **scoped)
    snoozes, due_dates, wake_history = read_tasks(connection, operational_tz=tz_name, **scoped)
    timers, timer_history = read_system(connection, operational_tz=tz_name, environ=environ, **shared)
    due_now, upcoming, later, recurring, ended, system = [], [], [], [], [], list(timers)

    def soon(item):
        """Also true for an overdue time."""
        moment = parse_utc(item['next_at'])
        return moment is not None and moment <= now + UPCOMING_WINDOW

    def place_once(item):
        if soon(item):
            upcoming.append(item)
        elif parse_utc(item['next_at']) is not None:
            later.append(item)

    def recently_ended(item):
        moment = parse_utc(item.get('ended_at'))
        return moment is not None and moment >= now - ENDED_WINDOW

    for item in sessions:
        kind, status = item['when_raw'].get('kind'), item['status']
        if status == 'ended':
            if recently_ended(item):
                ended.append(item)
            continue
        if kind in ('cron', 'interval'):
            recurring.append(item)
        if kind == 'once':
            place_once(item)
        elif status == 'active' and soon(item):
            upcoming.append(item)

    for item in broadcasts:
        kind, status = item['when_raw'].get('kind'), item['status']
        if status in ('cancelled', 'ended'):
            if recently_ended(item):
                ended.append(item)
            continue
        if kind in ('cron', 'interval'):
            recurring.append(item)
        if status == 'active' or (status == 'paused' and kind == 'once'):
            if kind == 'once':
                place_once(item)
            elif soon(item):
                upcoming.append(item)

    for item in reminders:
        status, repeats = item['status'], item['when_raw'].get('kind') == 'cron'
        live = status in ('scheduled', 'due')
        if status == 'due':
            due_now.append(item)
        if repeats and (live or status == 'paused'):
            recurring.append(item)
        if live:
            if not repeats:
                place_once(item)
            elif soon(item):
                upcoming.append(item)
        elif status in ('dismissed', 'cancelled') and recently_ended(item):
            ended.append(item)
        if item.get('system_kind') in ('browser_cleanup', 'calendar_alert') and (live or recently_ended(item)):
            system.append(item)

    for item in routines:
        if item['status'] in ('retired', 'ended'):
            if recently_ended(item):
                ended.append(item)
            continue
        recurring.append(item)
        if item['status'] == 'active' and not item['archived_project'] and soon(item):
            upcoming.append(item)

    for item in [*snoozes, *read_sends(connection, **shared)]:
        place_once(item)
    upcoming += [item for item in timers if item['status'] == 'active' and soon(item)]

    history = [*session_history, *broadcast_history, *reminder_history, *routine_history, *wake_history,
               *timer_history]
    groups = {
        'due_now': _ordered(due_now, lambda item: _seconds(
            (item.get('when_raw') or {}).get('due_at') or item.get('next_at'))),
        'upcoming': _ordered(upcoming, lambda item: _seconds(item.get('next_at'))),
        'later': _ordered(later, lambda item: _seconds(item.get('next_at'))),
        'recurring': sorted(recurring, key=lambda item: (item['kind'], (item['name'] or '').lower(), item['id'])),
        'ended': _ordered(ended, lambda item: -_seconds(item.get('ended_at'), 0.0)),
        'due_dates': due_dates,
        'system': system,
        'history': _ordered(history, lambda row: -_seconds(row.get('fired_at'), 0.0))[:HISTORY_LIMIT],
    }
    return {'generated_at': stamp_utc(now), 'operational_timezone': tz_name, 'groups': groups,
            'facets': _facets(groups)}


def scheduled_view(runtime, *, now: datetime | None = None,
                   environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Behind ``GET /api/root/scheduled``."""
    runtime_directory = getattr(getattr(runtime, 'paths', None), 'runtime', None)
    with runtime.database.read() as uow:
        return build_scheduled_view(uow, now=now, runtime_directory=runtime_directory, environ=environ)
