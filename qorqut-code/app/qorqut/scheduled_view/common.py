from datetime import datetime, timedelta, timezone
import json
import re

from qorqut_operations import local_time
from qorqut_operations.background.schedule import RoutineError, parse_cron, zone

from qorqut.schedules.timing import next_non_fold_slot

UTC = timezone.utc
UPCOMING_WINDOW = timedelta(days=7)
ENDED_WINDOW = timedelta(days=30)
HISTORY_LIMIT = 200
NEXT_TIMES_LIMIT = 3


def parse_utc(value):
    if value is None or value == '':
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
        except ValueError:
            return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def stamp_utc(moment):
    return None if moment is None else moment.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def restamp(value):
    return stamp_utc(parse_utc(value))


def json_loads_safe(value, default):
    if value is None:
        return default
    if not isinstance(value, (str, bytes)):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def json_dict(value):
    found = json_loads_safe(value, {})
    return found if isinstance(found, dict) else {}


def table_exists(connection, *names):
    return all(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
               for name in names)


def load_principals(connection):
    if not table_exists(connection, 'principals'):
        return {}
    return {row['id']: {'id': row['id'], 'kind': row['kind'], 'name': row['display_name'] or row['id'],
                        'active': bool(row['active'])}
            for row in connection.execute('SELECT id, kind, display_name, active FROM principals').fetchall()}


def load_projects(connection):
    if not table_exists(connection, 'projects'):
        return {}
    return {row['id']: {'id': row['id'], 'slug': row['slug'], 'name': row['name'] or row['slug'] or row['id'],
                        'archived': row['archived_at'] is not None}
            for row in connection.execute('SELECT id, slug, name, archived_at FROM projects').fetchall()}


def principal_ref(principals, principal_id):
    if not principal_id:
        return None
    found = principals.get(principal_id) or {'id': principal_id, 'name': principal_id, 'kind': 'unknown'}
    return {key: found[key] for key in ('id', 'name', 'kind')}


def principal_refs(principals, ids):
    return [principal_ref(principals, identity) for identity in ids if identity]


def principal_name(principals, principal_id, fallback='unknown'):
    found = principals.get(principal_id) if principal_id else None
    return found['name'] if found and found.get('name') else fallback


def project_ref(projects, project_id):
    if not project_id:
        return None
    found = projects.get(project_id)
    return dict(found) if found else {'id': project_id, 'slug': project_id, 'name': project_id, 'archived': False}


def scope_of(row):
    return row['scope'] or ('project' if row['project_id'] else 'global')


def operational_timezone_name(explicit=None):
    if explicit:
        try:
            zone(explicit)
            return explicit
        except RoutineError:
            pass
    try:
        name = local_time.current_timezone()
        if name:
            zone(name)
            return name
    except Exception:
        pass
    return 'UTC'


def next_cron_times(cron_expr, tz_name, after, *, first_stored=None):
    try:
        zone(tz_name)
        parse_cron(cron_expr)
    except RoutineError:
        return []
    slots, cursor = [], after
    if first_stored is not None:
        slots.append(stamp_utc(first_stored))
        cursor = max(after, first_stored)
    try:
        while len(slots) < NEXT_TIMES_LIMIT:
            cursor = next_non_fold_slot(cron_expr, cursor, tz_name)
            slots.append(stamp_utc(cursor))
    except RoutineError:
        pass
    return slots


_DAYS = ('Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat')


def _every(count, unit):
    return f"Every {count} {unit}{'s' if count != 1 else ''}"


def describe_cron(cron_expr):
    parts = (cron_expr or '').split()
    if len(parts) != 5:
        return cron_expr or ''
    minute, hour, dom, month, dow = parts
    every_minute, every_hour = (re.fullmatch(r'\*/(\d+)', part) for part in (minute, hour))
    fixed = re.fullmatch(r'\d+', minute)
    if dom == month == '*':
        if dow == '*':
            if every_minute and hour == '*':
                return _every(int(every_minute[1]), 'minute')
            if every_hour and minute == '0':
                return _every(int(every_hour[1]), 'hour')
            if every_hour and fixed:
                return f'Every {int(every_hour[1])} hours at :{int(minute):02d}'
            span = re.fullmatch(r'(\d+)-(\d+)', hour)
            if span and fixed:
                first, last = (f'{int(value):02d}:{int(minute):02d}' for value in span.groups())
                return f'Daily every hour {first}–{last}'
        if fixed and re.fullmatch(r'[\d,]+', hour):
            times = ', '.join(f'{int(value):02d}:{int(minute):02d}' for value in hour.split(','))
            if dow == '*':
                return f'Daily at {times}'
            if re.fullmatch(r'[\d,]+', dow):
                return f"{', '.join(_DAYS[int(day) % 7] for day in dow.split(','))} at {times}"
    return f'Cron {cron_expr}'


def describe_interval(every_seconds):
    if every_seconds <= 0:
        return 'Interval'
    for size, one, unit in ((86400, 'Daily', 'days'), (3600, 'Hourly', 'hours'), (60, 'Every minute', 'minutes')):
        if every_seconds % size == 0:
            count = every_seconds // size
            return one if count == 1 else f'Every {count} {unit}'
    return f'Every {every_seconds} seconds'


def last_firing(at, outcome, summary, cost_usd=None):
    return {'at': at, 'outcome': outcome, 'summary': summary, 'cost_usd': cost_usd}


def first_by(rows, key):
    found = {}
    for row in rows:
        found.setdefault(row[key], row)
    return found


def unclaimed_firings(connection, schedules):
    """``schedules`` is an SQL condition; newest first."""
    if not table_exists(connection, 'schedule_firings', 'schedules'):
        return []
    return connection.execute(
        'SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, '
        's.name AS schedule_name, s.scope, s.project_id '
        f'FROM schedule_firings f JOIN schedules s ON s.id = f.schedule_id AND {schedules} '
        "WHERE f.claim_outcome != 'claimed' ORDER BY f.fired_at DESC, f.id DESC").fetchall()


def add_unclaimed(latest, firings):
    for schedule_id, row in first_by(firings, 'schedule_id').items():
        at = restamp(row['fired_at'])
        current = latest.get(schedule_id)
        if current is None or (at and (current['at'] or '') < at):
            latest[schedule_id] = last_firing(at, row['claim_outcome'], row['detail'])
    return latest


def make_item(*, id, kind, name, who, scope, project, when_words, when_raw, timezone, next_times, status, text=None,
              next_at=None, status_reason=None, created_by='unknown', created_by_id=None, approved_by=None,
              approval=None, last_firing=None, system_kind=None, collapse_group=None, time_critical=False,
              ended_at=None):
    return {'id': id, 'kind': kind, 'system_kind': system_kind, 'collapse_group': collapse_group, 'name': name,
            'text': name if text is None else text, 'who': who, 'scope': scope, 'project': project,
            'when_words': when_words, 'when_raw': when_raw, 'timezone': timezone,
            'next_at': next_times[0] if next_times else next_at, 'next_times': next_times, 'status': status,
            'status_reason': status_reason, 'created_by': created_by or 'unknown', 'created_by_id': created_by_id,
            'approved_by': approval['by'] if approval else approved_by, 'approval': approval,
            'last_firing': last_firing, 'archived_project': bool(project and project.get('archived')),
            'time_critical': time_critical, 'ended_at': ended_at}


def make_history(*, id, kind, schedule_id, name, who, scope, project, fired_at, slot, outcome, summary=None,
                 cost_usd=None, system_kind=None, collapse_group=None):
    return {'id': id, 'kind': kind, 'system_kind': system_kind, 'collapse_group': collapse_group,
            'schedule_id': schedule_id, 'name': name, 'who': who, 'scope': scope, 'project': project,
            'fired_at': fired_at, 'slot': slot, 'outcome': outcome, 'summary': summary, 'cost_usd': cost_usd}


def unclaimed_history(row, projects, kind, name, **extra):
    return make_history(
        id=row['id'], kind=kind, schedule_id=row['schedule_id'], name=name, who=[], scope=scope_of(row),
        project=project_ref(projects, row['project_id']), fired_at=restamp(row['fired_at']) or row['fired_at'],
        slot=restamp(row['slot']), outcome=row['claim_outcome'], summary=row['detail'], **extra)
