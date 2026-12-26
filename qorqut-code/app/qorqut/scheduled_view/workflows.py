from qorqut_operations.background.schedule import RoutineError, zone

from qorqut.schedules.timing import interval_period, next_non_fold_slot, parse_instant, stamp

from .common import (
    HISTORY_LIMIT, NEXT_TIMES_LIMIT, describe_cron, describe_interval, first_by, json_dict, json_loads_safe,
    last_firing, make_history, make_item, parse_utc, principal_name, principal_refs, project_ref,
    restamp, scope_of, stamp_utc, table_exists)

_SESSION_COLUMNS = {
    'run_workflow_ref': 'se.workflow_ref',
    'run_description': 'se.title',
    'run_type': 'se.type',
    'run_state': 'se.state',
    'run_at': "coalesce(nullif(se.ended_at, ''), nullif(se.started_at, ''), nullif(se.created_at, ''))",
    'run_summary': '(SELECT u.text FROM session_updates u WHERE u.session_id = se.id '
                   'ORDER BY u.created_at DESC, u.id DESC LIMIT 1)',
}


def describe_when(when):
    kind = when.get('kind')
    if kind == 'cron':
        return describe_cron(str(when.get('cron') or ''))
    if kind == 'interval':
        try:
            return describe_interval(int(interval_period(when).total_seconds()))
        except RoutineError:
            return 'Interval'
    return 'Once' if kind == 'once' else 'Scheduled'


def _instant(raw):
    try:
        return parse_instant(raw) if raw else None
    except RoutineError:
        return None


def schedule_next_times(row, when, now, fallback_tz):
    kind, status = when.get('kind'), row['status']
    first = _instant(row['next_at'])
    if status == 'ended':
        return []
    if kind == 'once':
        at = first if row['next_at'] else _instant(when.get('at'))
        return [stamp(at)] if at else []
    limit = NEXT_TIMES_LIMIT
    if isinstance(when.get('max_occurrences'), int):
        limit = min(limit, when['max_occurrences'] - (row['occurrence_count'] or 0))
    if status != 'active' or limit <= 0:
        return []
    slots = []
    if kind == 'cron':
        cron = str(when.get('cron') or '')
        tz_name = str(when.get('timezone') or fallback_tz or 'UTC')
        slots = [first] if first else []
        try:
            while len(slots) < limit:
                slots.append(next_non_fold_slot(cron, max(now, slots[-1]) if slots else now, tz_name))
        except RoutineError:
            pass
    elif kind == 'interval':
        try:
            period = interval_period(when)
        except RoutineError:
            return []
        if not first:
            if not when.get('at'):
                first = now + period
            else:
                first = _instant(when['at'])
                if first is not None and first <= now:
                    first += ((now - first) // period + 1) * period
        slots = [first + step * period for step in range(limit)] if first else []
    return [stamp(slot) for slot in slots]


def resolve_approval(connection, raw, principals):
    approval = json_dict(raw)
    if not approval:
        return None
    by_id = approval.get('approved_by') or approval.get('by')
    approved_at, signoff_id = approval.get('approved_at'), approval.get('signoff_id')
    if not by_id and signoff_id and table_exists(connection, 'signoffs'):
        signoff = connection.execute('SELECT decision_json, applied_at FROM signoffs WHERE id=?', (signoff_id,)).fetchone()
        if signoff is not None:
            decision = json_dict(signoff['decision_json'])
            by_id = decision.get('by')
            approved_at = approved_at or decision.get('at') or signoff['applied_at']
    by = principal_name(principals, by_id, fallback=by_id) if isinstance(by_id, str) and by_id else None
    return {'signoff_id': signoff_id, 'approved_at': restamp(approved_at), 'by': by}


def _agent_type(agent_type):
    name = str(agent_type or 'general')
    return {'id': name, 'name': name, 'kind': 'agent_type'}


def _brief_line(brief):
    text = ' '.join(str(brief or '').split())
    return text[:120] + ('…' if len(text) > 120 else '')


def _session_firings(connection):
    if not table_exists(connection, 'schedule_firings', 'schedules'):
        return []
    has_sessions = table_exists(connection, 'sessions', 'session_updates')
    columns = ', '.join(f"{column if has_sessions else 'NULL'} AS {name}" for name, column in _SESSION_COLUMNS.items())
    join = "LEFT JOIN sessions se ON se.id = json_extract(f.produced_ref_json, '$.session_id') " if has_sessions else ''
    return connection.execute(
        'SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, '
        f's.name AS schedule_name, s.scope, s.project_id, s.action_ref_json, {columns} FROM schedule_firings f '
        f"JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' {join}"
        'ORDER BY f.fired_at DESC, f.id DESC').fetchall()


def _started(firing):
    return firing['claim_outcome'] == 'claimed' and firing['run_state'] is not None


def _outcome(firing):
    return f"claimed ({firing['run_state']})" if _started(firing) else firing['claim_outcome']


def _run_fields(run):
    result = json_dict(run['result_json'])
    at = restamp(run['finished_at'] or run['started_at'] or run['queued_at'])
    return last_firing(at, run['state'], result.get('summary') or result.get('reason'))


def _last_firings(connection, firings):
    latest = {}
    for schedule_id, row in first_by(firings, 'schedule_id').items():
        at, summary = row['fired_at'], row['detail']
        if _started(row):
            at, summary = row['run_at'] or at, row['run_summary'] or summary
        latest[schedule_id] = last_firing(restamp(at), _outcome(row), summary)
    if table_exists(connection, 'workflow_runs'):
        for run in connection.execute(
                'SELECT schedule_id, state, queued_at, started_at, finished_at, result_json '
                'FROM workflow_runs WHERE schedule_id IS NOT NULL ORDER BY queued_at DESC, id DESC').fetchall():
            latest.setdefault(run['schedule_id'], _run_fields(run))
    return latest


def _linked_tasks(connection, task_ids):
    shown = []
    for task_id in task_ids or ():
        task = connection.execute('SELECT title, status, archived FROM tasks WHERE id=?', (task_id,)).fetchone()
        shown.append({'id': task_id} if task is None else {
            'id': task_id, 'title': task['title'], 'status': 'archived' if task['archived'] else task['status']})
    return shown


def _schedule_item(connection, row, now, operational_tz, principals, projects, latest):
    when, action = json_dict(row['when_json']), json_dict(row['action_ref_json'])
    workflow = str(action.get('workflow') or _brief_line(action.get('brief')) or row['name'] or row['id'])
    tz_name = when.get('timezone') or operational_tz or 'UTC'
    tasks = _linked_tasks(connection, action.get('task_ids'))
    when_raw = {
        **when, 'workflow_ref': action.get('workflow'), 'brief': action.get('brief'),
        'type': action.get('type') or 'general', 'model': action.get('model'),
        'toolkits': action.get('toolkits') or [], 'arguments': action.get('arguments') or {},
        **({'tasks': tasks} if tasks else {}),
        'last_slot': row['last_slot'], 'occurrence_count': row['occurrence_count'],
        **{key: principal_name(principals, row[key]) if row[key] else None for key in ('updated_by', 'paused_by')}}
    return make_item(
        id=row['id'], kind='session', name=row['name'] or workflow, text=workflow,
        who=[_agent_type(action.get('type'))], scope=scope_of(row), project=project_ref(projects, row['project_id']),
        when_words=describe_when(when), when_raw=when_raw, timezone=tz_name,
        next_times=schedule_next_times(row, when, now, tz_name), status=row['status'],
        status_reason=row['paused_reason'], created_by=principal_name(principals, row['created_by']),
        created_by_id=row['created_by'], approval=resolve_approval(connection, row['approval_json'], principals),
        last_firing=latest.get(row['id']),
        ended_at=restamp(row['updated_at']) if row['status'] == 'ended' else None)


def _runs_before_schedules(connection):
    if not table_exists(connection, 'workflow_runs'):
        return []
    unnamed = ('AND NOT EXISTS (SELECT 1 FROM schedule_firings f '
               "WHERE json_extract(f.produced_ref_json, '$.workflow_run_id') = workflow_runs.id) "
               if table_exists(connection, 'schedule_firings') else '')
    return connection.execute(
        'SELECT id, workflow_ref, description, agent_id, state, schedule_id, queued_at, started_at, finished_at, '
        f"result_json FROM workflow_runs WHERE (requested_kind='schedule' OR schedule_id IS NOT NULL) {unnamed}"
        'ORDER BY queued_at DESC, id DESC LIMIT ?', (HISTORY_LIMIT,)).fetchall()


def read_workflows(connection, *, now, operational_tz, principals, projects):
    items, history = [], []
    firings = _session_firings(connection)
    if table_exists(connection, 'schedules'):
        latest = _last_firings(connection, firings)
        rows = connection.execute(
            'SELECT id, scope, project_id, name, created_by, updated_by, updated_at, when_json, occurrence_count, '
            'next_at, last_slot, action_ref_json, status, paused_reason, paused_by, approval_json '
            "FROM schedules WHERE action_kind='session' ORDER BY created_at, id").fetchall()
        items = [_schedule_item(connection, row, now, operational_tz, principals, projects, latest) for row in rows]
    for row in firings[:HISTORY_LIMIT]:
        action = json_dict(row['action_ref_json'])
        history.append(make_history(
            id=row['id'], kind='session', schedule_id=row['schedule_id'],
            name=row['schedule_name'] or row['run_workflow_ref'] or action.get('workflow') or row['schedule_id'],
            who=[_agent_type(row['run_type'] or action.get('type'))], scope=scope_of(row),
            project=project_ref(projects, row['project_id']), fired_at=restamp(row['fired_at']) or row['fired_at'],
            slot=restamp(row['slot']), outcome=_outcome(row),
            summary=row['run_summary'] or row['detail'] or row['run_description'] or None))
    names = {item['id']: item['name'] for item in items}
    for row in _runs_before_schedules(connection):
        run = _run_fields(row)
        history.append(make_history(
            id=row['id'], kind='session', schedule_id=row['schedule_id'],
            name=names.get(row['schedule_id'], row['workflow_ref']),
            who=principal_refs(principals, [row['agent_id']]), scope='global', project=None,
            fired_at=run['at'] or row['queued_at'], slot=restamp(row['queued_at']), outcome=run['outcome'],
            summary=run['summary'] or row['description'] or None))
    return items, history


def _task_assignees(connection):
    assigned = {}
    if table_exists(connection, 'relationships'):
        for row in connection.execute("SELECT project_id, from_id, to_id FROM relationships "
                                      "WHERE from_type='task' AND role='assigned_to' ORDER BY rowid").fetchall():
            assigned.setdefault((row['project_id'], row['from_id']), []).append(row['to_id'])
    return assigned


def _task_who(task, assigned, principals):
    base = assigned.get((task['project_id'], task['id'])) or [task['created_by']]
    workers = json_loads_safe(task['worker_ids_json'], [])
    ids = [*base, *(workers if isinstance(workers, list) else [])]
    return principal_refs(principals, dict.fromkeys(pid for pid in ids if isinstance(pid, str)))


def _last_wakes(connection):
    if not table_exists(connection, 'task_snooze_wakes'):
        return {}
    latest = {}
    for row in connection.execute(
            'SELECT project_id, task_id, snooze_generation, snoozed_until, created_at '
            'FROM task_snooze_wakes ORDER BY created_at DESC, snooze_generation DESC').fetchall():
        latest.setdefault((row['project_id'], row['task_id']), last_firing(
            restamp(row['created_at']), 'woken', f"Generation {row['snooze_generation']}"))
    return latest


def read_tasks(connection, *, now, operational_tz, principals, projects):
    snoozes, due_dates, history = [], [], []
    assigned = _task_assignees(connection)
    if table_exists(connection, 'tasks'):
        wakes = _last_wakes(connection)
        today = now.astimezone(zone(operational_tz)).date().isoformat()
        for row in connection.execute(
                'SELECT project_id, id, title, status, due, worker_ids_json, archived, created_by, '
                'snoozed_until, snooze_generation, created_at, updated_at '
                "FROM tasks WHERE archived=0 AND status NOT IN ('done','cancelled') "
                'AND (snoozed_until IS NOT NULL OR due IS NOT NULL) ORDER BY id').fetchall():
            common = dict(
                id=row['id'], name=row['title'], who=_task_who(row, assigned, principals),
                scope='project' if row['project_id'] else 'global', project=project_ref(projects, row['project_id']),
                created_by=principal_name(principals, row['created_by']), created_by_id=row['created_by'])
            wake_at = parse_utc(row['snoozed_until'])
            if wake_at is not None and wake_at > now:
                snoozes.append(make_item(
                    **common, kind='task_snooze', when_words='Wakes up at scheduled time',
                    when_raw={'kind': 'snooze', 'snoozed_until': row['snoozed_until'],
                              'snooze_generation': row['snooze_generation']},
                    timezone=operational_tz, next_times=[stamp_utc(wake_at)], status='snoozed',
                    status_reason=row['status'], last_firing=wakes.get((row['project_id'], row['id']))))
            due = row['due']
            if isinstance(due, str) and due > today:
                due_dates.append(make_item(
                    **common, kind='task_due', when_words=f'Due {due}', when_raw={'kind': 'due_date', 'due': due},
                    timezone=None, next_at=due, next_times=[], status=row['status']))
    if table_exists(connection, 'task_snooze_wakes'):
        for row in connection.execute(
                'SELECT w.project_id, w.task_id AS id, w.snooze_generation, w.snoozed_until, w.created_at, '
                't.title, t.created_by, t.worker_ids_json '
                'FROM task_snooze_wakes w LEFT JOIN tasks t ON t.project_id IS w.project_id AND t.id=w.task_id '
                'ORDER BY w.created_at DESC, w.snooze_generation DESC LIMIT ?', (HISTORY_LIMIT,)).fetchall():
            history.append(make_history(
                id=f"{row['project_id'] or 'global'}:{row['id']}:{row['snooze_generation']}", kind='task_snooze',
                schedule_id=row['id'], name=row['title'] or row['id'],
                who=[] if row['title'] is None else _task_who(row, assigned, principals),
                scope='project' if row['project_id'] else 'global', project=project_ref(projects, row['project_id']),
                fired_at=restamp(row['created_at']) or row['created_at'], slot=restamp(row['snoozed_until']),
                outcome='woken', summary=f"Generation {row['snooze_generation']}"))
    due_dates.sort(key=lambda item: (item['next_at'] or '', item['id']))
    return snoozes, due_dates, history
