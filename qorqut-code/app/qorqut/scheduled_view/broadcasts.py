from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

from qorqut_operations.background.schedule import RoutineError

from qorqut.schedules.timing import interval_period

from .common import (
    HISTORY_LIMIT, add_unclaimed, describe_cron, first_by, json_dict, json_loads_safe, last_firing, make_history,
    make_item, next_cron_times, parse_utc, principal_name, principal_refs, project_ref, restamp,
    scope_of, stamp_utc, table_exists, unclaimed_firings, unclaimed_history)
from .workflows import describe_when, resolve_approval, schedule_next_times

_MESSAGE = "s.action_kind = 'message' AND json_extract(s.action_ref_json, '$.reminder_id') IS "
_CALENDAR_ALERT = re.compile(r'^In \d+ min: .+ at \d{1,2}:\d{2} [AP]M$')


def _summarize(deliveries):
    """``(outcome, latest instant or None, label)``"""
    states = {entry['state'] for entry in deliveries}
    outcome = deliveries[0]['state'] if len(states) == 1 else 'mixed'
    moments = [parse_utc(entry['finished_at'] or entry['created_at']) for entry in deliveries]
    count = len(deliveries)
    label = f"Occurrence {deliveries[0]['occurrence']} ({count} recipient{'s' if count != 1 else ''})"
    return outcome, max((moment for moment in moments if moment is not None), default=None), label


def _latest_deliveries(connection):
    if not table_exists(connection, 'broadcast_deliveries'):
        return {}
    groups = {}
    for row in connection.execute(
            'SELECT broadcast_id, occurrence, state, detail, created_at, finished_at '
            'FROM broadcast_deliveries ORDER BY created_at DESC, broadcast_id, occurrence DESC').fetchall():
        group = groups.setdefault(row['broadcast_id'], [])
        if not group or group[0]['occurrence'] == row['occurrence']:
            group.append(row)
    latest = {}
    for broadcast_id, deliveries in groups.items():
        outcome, moment, label = _summarize(deliveries)
        latest[broadcast_id] = last_firing(stamp_utc(moment), outcome, label)
    return latest


def _broadcast_status(row):
    status, reason = row['status'], row['paused_reason']
    if status != 'paused':
        return status, None
    return ('ended', 'completed') if reason == 'finished' else ('paused', reason)


def read_broadcasts(connection, *, now: datetime, principals: dict[str, dict[str, Any]],
                    projects: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    items, history, names, schedule_ids = [], [], {}, {}
    unclaimed = unclaimed_firings(connection, _MESSAGE + 'NULL')
    if table_exists(connection, 'schedules'):
        has_payload = table_exists(connection, 'broadcasts')
        payload = ('b.message AS message, b.recipients_json AS recipients_json, b.delivery AS delivery' if has_payload
                   else 'NULL AS message, NULL AS recipients_json, NULL AS delivery')
        join = "LEFT JOIN broadcasts b ON b.id = json_extract(s.action_ref_json, '$.broadcast_id') " if has_payload else ''
        rows = connection.execute(
            'SELECT s.id, s.scope, s.project_id, s.name, s.created_by, s.updated_at, s.when_json, s.occurrence_count, '
            's.next_at, s.last_slot, s.action_ref_json, s.status, s.paused_reason, s.paused_by, s.approval_json, '
            f"{payload} FROM schedules s {join}WHERE s.action_kind='message' "
            "AND json_extract(s.action_ref_json, '$.reminder_id') IS NULL ORDER BY s.created_at, s.id").fetchall()
        broadcast_of = {row['id']: str(json_dict(row['action_ref_json']).get('broadcast_id') or row['id'])
                        for row in rows}
        deliveries = _latest_deliveries(connection)
        firings = add_unclaimed({sid: deliveries[bid] for sid, bid in broadcast_of.items() if bid in deliveries},
                                unclaimed)
        for row in rows:
            broadcast_id = broadcast_of[row['id']]
            name = names[broadcast_id] = row['name'] or broadcast_id
            schedule_ids[broadcast_id] = row['id']
            when = json_dict(row['when_json'])
            recipients = json_loads_safe(row['recipients_json'], [])
            who = principal_refs(principals, [
                entry.get('agent_id') for entry in (recipients if isinstance(recipients, list) else [])
                if isinstance(entry, dict)])
            status, reason = _broadcast_status(row)
            tz_name = when.get('timezone')
            raw = {**when, 'delivery': row['delivery'], 'occurrence_count': row['occurrence_count'],
                   'next_at': row['next_at']}
            if when.get('kind') == 'interval':
                try:
                    raw['every_seconds'] = int(interval_period(when).total_seconds())
                except RoutineError:
                    pass
            items.append(make_item(
                id=row['id'], kind='broadcast', name=name, text=name if row['message'] is None else row['message'],
                who=who, scope=scope_of(row), project=project_ref(projects, row['project_id']),
                when_words=describe_when(when), when_raw=raw, timezone=tz_name,
                next_times=[] if status == 'ended' else schedule_next_times(row, when, now, tz_name or 'UTC'),
                status=status, status_reason=reason, created_by=principal_name(principals, row['created_by']),
                created_by_id=row['created_by'],
                approval=resolve_approval(connection, row['approval_json'], principals),
                last_firing=firings.get(row['id']),
                ended_at=restamp(row['updated_at']) if status == 'ended' else None))

    if table_exists(connection, 'broadcast_deliveries'):
        groups = {}
        for row in connection.execute(
                'SELECT broadcast_id, occurrence, recipient_id, project_id, state, payload_json, '
                'detail, created_at, finished_at FROM broadcast_deliveries '
                'ORDER BY created_at DESC, broadcast_id, occurrence DESC LIMIT ?', (HISTORY_LIMIT * 4,)).fetchall():
            key = (row['broadcast_id'], row['occurrence'])
            if key in groups or len(groups) < HISTORY_LIMIT:
                groups.setdefault(key, []).append(dict(row))
        for (broadcast_id, occurrence), deliveries in groups.items():
            first = deliveries[0]
            payload = json_loads_safe(first['payload_json'], {})
            is_dict = isinstance(payload, dict)
            project_id = payload.get('scope_project_id') if is_dict else first['project_id']
            outcome, moment, label = _summarize(deliveries)
            details = [entry['detail'] for entry in deliveries if entry['detail']]
            history.append(make_history(
                id=f'{broadcast_id}:{occurrence}', kind='broadcast',
                schedule_id=schedule_ids.get(broadcast_id, broadcast_id),
                name=names.get(broadcast_id) or broadcast_id,
                who=principal_refs(principals, dict.fromkeys(entry['recipient_id'] for entry in deliveries)),
                scope='project' if project_id else 'global', project=project_ref(projects, project_id),
                fired_at=stamp_utc(moment or parse_utc(first['created_at'])) or first['created_at'],
                slot=restamp(payload.get('scheduled_at') if is_dict else None), outcome=outcome,
                summary=' · '.join([label, *details[:1]])))

    history += [unclaimed_history(row, projects, 'broadcast', row['schedule_name'] or row['schedule_id'])
                for row in unclaimed[:HISTORY_LIMIT]]
    return items, history


def _tracked_alerts(runtime_directory):
    if not runtime_directory:
        return set()
    path = Path(runtime_directory) / 'calendar-alerts.json'
    try:
        data = json.loads(path.read_text()) if path.exists() else None
    except (OSError, ValueError, UnicodeError):
        return set()
    return set(data) if isinstance(data, dict) else set()


def _is_calendar_alert(row, tracked, when):
    return row['id'] in tracked or bool(
        row['project_id'] is None and row['time_critical'] and when.get('kind') == 'once'
        and _CALENDAR_ALERT.match(row['text'] or ''))


def _reminder_status(row):
    if row['status'] == 'ended':
        return 'dismissed' if row['last_close'] == 'dismissed' else 'cancelled'
    if row['current_occurrence_id'] is not None:
        return 'due'
    return 'paused' if row['status'] == 'paused' else 'scheduled'


def _occurrence_outcome(row):
    via = json_dict(row['receipt_json']).get('kind')
    return row['close_reason'] or ('published' if row['published_at'] else 'pending'), f'via {via}' if via else None


def _last_occurrences(connection, unclaimed):
    latest = {}
    if table_exists(connection, 'reminder_occurrences'):
        rows = connection.execute(
            'SELECT id, reminder_id, due_at, created_at, receipt_json, published_at, close_reason, closed_at '
            'FROM reminder_occurrences ORDER BY created_at DESC, id DESC').fetchall()
        latest = {reminder_id: last_firing(restamp(row['published_at'] or row['created_at']), *_occurrence_outcome(row))
                  for reminder_id, row in first_by(rows, 'reminder_id').items()}
    return add_unclaimed(latest, unclaimed)


def _reminder_item(row, when, now, principals, projects, system_kind, ended_by, firing):
    status = _reminder_status(row)
    recurring = when.get('kind') == 'cron'
    tz_name = when.get('timezone')
    next_at = parse_utc(row['next_at'])
    next_times = []
    if status in ('scheduled', 'due'):
        if recurring and tz_name:
            next_times = next_cron_times(when.get('cron'), tz_name, now, first_stored=next_at)
        elif next_at is not None:
            next_times = [stamp_utc(next_at)]
        elif when.get('kind') == 'once' and status == 'scheduled':
            # The engine has not stored the first slot of this one-off yet.
            planned = parse_utc(when.get('at') or None)
            next_times = [stamp_utc(planned)] if planned else []
    if recurring:
        words = describe_cron(when.get('cron'))
        raw = {'kind': 'cron', 'schedule': when.get('cron'), 'timezone': tz_name, 'next_at': row['next_at'],
               'due_at': row['due_at']}
    else:
        words, raw = 'Once', {'kind': 'once', 'at': row['next_at'] or when.get('at') or row['due_at']}
    return make_item(
        id=row['id'], kind='reminder', name=row['text'], who=principal_refs(principals, [row['recipient_id']]),
        scope='project' if row['project_id'] else 'global', project=project_ref(projects, row['project_id']),
        when_words=words, when_raw=raw, timezone=tz_name, next_times=next_times, status=status,
        status_reason=ended_by or (row['paused_reason'] if status == 'paused' else None),
        created_by=principal_name(principals, row['creator_id']), created_by_id=row['creator_id'],
        last_firing=firing, system_kind=system_kind, collapse_group=None if ended_by else system_kind,
        time_critical=bool(row['time_critical']),
        ended_at=restamp(row['updated_at']) if status in ('dismissed', 'cancelled') else None)


def read_reminders(connection, *, now, principals, projects, runtime_directory=None):
    items, history, by_id = [], [], {}
    cleanups = set()
    if table_exists(connection, 'browser_cleanup_enrollments'):
        cleanups = {row['reminder_id'] for row in
                    connection.execute('SELECT reminder_id FROM browser_cleanup_enrollments').fetchall()}
    tracked = _tracked_alerts(runtime_directory)
    unclaimed = unclaimed_firings(connection, _MESSAGE + 'NOT NULL')
    has_occurrences = table_exists(connection, 'reminder_occurrences')

    if table_exists(connection, 'reminders', 'schedules'):
        firings = _last_occurrences(connection, unclaimed)
        last_close = ('(SELECT o.close_reason FROM reminder_occurrences o WHERE o.reminder_id = r.id '
                      'ORDER BY o.created_at DESC, o.id DESC LIMIT 1)' if has_occurrences else 'NULL')
        for row in connection.execute(
                'SELECT r.id, r.project_id, r.creator_id, r.recipient_id, r.text, r.time_critical, r.due_at, '
                'r.current_occurrence_id, r.created_at, s.status, s.paused_reason, s.next_at, s.updated_at, '
                f's.when_json, s.legacy_ref, {last_close} AS last_close '
                "FROM reminders r JOIN schedules s ON s.id = r.id AND s.action_kind = 'message' "
                "AND json_extract(s.action_ref_json, '$.reminder_id') IS NOT NULL ORDER BY r.created_at, r.id"
                ).fetchall():
            when = json_dict(row['when_json'])
            system_kind = ('browser_cleanup' if row['id'] in cleanups
                           else 'calendar_alert' if _is_calendar_alert(row, tracked, when) else None)
            # An item that the upgrade ended keeps its own row, with the reason.
            ended_by = json_dict(row['legacy_ref']).get('ended_by')
            item = _reminder_item(row, when, now, principals, projects, system_kind, ended_by, firings.get(row['id']))
            by_id[row['id']] = item
            items.append(item)

    def shared(reminder_id):
        item = by_id.get(reminder_id, {})
        return item.get('name'), {key: item.get(key) for key in ('system_kind', 'collapse_group')}

    if has_occurrences:
        for row in connection.execute(
                'SELECT id, reminder_id, project_id, recipient_id, due_at, created_at, '
                'receipt_json, published_at, close_reason, closed_at '
                'FROM reminder_occurrences ORDER BY created_at DESC, id DESC LIMIT ?', (HISTORY_LIMIT,)).fetchall():
            name, extra = shared(row['reminder_id'])
            outcome, summary = _occurrence_outcome(row)
            history.append(make_history(
                id=row['id'], kind='reminder', schedule_id=row['reminder_id'], name=name or row['reminder_id'],
                who=principal_refs(principals, [row['recipient_id']]),
                scope='project' if row['project_id'] else 'global', project=project_ref(projects, row['project_id']),
                fired_at=restamp(row['published_at'] or row['created_at']) or row['created_at'],
                slot=restamp(row['due_at']), outcome=outcome, summary=summary, **extra))

    for row in unclaimed[:HISTORY_LIMIT]:
        name, extra = shared(row['schedule_id'])
        history.append(unclaimed_history(
            row, projects, 'reminder', name or row['schedule_name'] or row['schedule_id'], **extra))
    return items, history
