import json

from qorqut.agents.roles import LEARNING_APPLIER_ROLE, WATCHER_ROLE
from qorqut.experience import runs as experience_runs_mod
from qorqut.watcher import runs as watcher_runs_mod

from .common import (
    HISTORY_LIMIT, add_unclaimed, describe_cron, first_by, json_dict, json_loads_safe, last_firing, make_history,
    make_item, next_cron_times, principal_name, principal_ref, project_ref, restamp, table_exists, unclaimed_firings)
from .workflows import describe_when, resolve_approval, schedule_next_times

_RUNS = ('SELECT id, routine_id, project_id, slot, state, started_at, finished_at, result_json, cost_json '
         'FROM routine_runs ')
_PENDING = {'queued', 'running', 'applying', 'waiting_signoff', 'cancel_requested'}
_TARGETS = {'root': 'System (global)', 'each-project': 'System (each project)', 'project': 'System (project)'}
ACTION_DIGEST_CRON = '15 0 * * *'


def _created_routine(result_json):
    data = json_dict(result_json).get('data')
    if not isinstance(data, dict):
        return None
    routine, records = data.get('routine'), data.get('records')
    if isinstance(routine, dict) and routine.get('id'):
        return str(routine['id'])
    return next((str(record['id']) for record in (records if isinstance(records, list) else [])
                 if isinstance(record, dict) and 'job_kind' in record and record.get('id')), None)


def _provenance(connection, principals):
    creators, approvals = {}, {}
    for table, applied in (('idempotency_receipts', ''), ('apply_receipts', "AND state='applied' ")):
        if table_exists(connection, table):
            for row in connection.execute(
                    f'SELECT principal_id, result_json FROM {table} '
                    f"WHERE operation_name='routines_create' {applied}ORDER BY created_at ASC").fetchall():
                routine_id = _created_routine(row['result_json'])
                if routine_id:
                    creators.setdefault(routine_id, row['principal_id'])
    if table_exists(connection, 'signoffs'):
        for row in connection.execute(
                'SELECT id, proposer_principal_id, decision_json, apply_result_json, applied_at '
                "FROM signoffs WHERE operation_name='routines_create' AND state='applied' "
                'ORDER BY applied_at DESC').fetchall():
            routine_id = _created_routine(row['apply_result_json'])
            if not routine_id or routine_id in approvals:
                continue
            decision = json_loads_safe(row['decision_json'], {}) or {}
            by_id = decision.get('by')
            approvals[routine_id] = {
                'signoff_id': row['id'], 'approved_at': restamp(decision.get('at') or row['applied_at']),
                'by': principal_name(principals, by_id) if by_id else None}
            if row['proposer_principal_id']:
                creators.setdefault(routine_id, row['proposer_principal_id'])
    return creators, approvals


def _legacy_creator(metadata, principals):
    found = metadata
    for key in ('legacy', 'definition', 'by'):
        found = found.get(key) if isinstance(found, dict) else None
    if not isinstance(found, str) or not found.strip():
        return None, 'unknown'
    if not found.startswith('human:'):
        return None, found
    handle = found.split(':', 1)[1].strip().lower()
    for principal_id, info in principals.items():
        if info['kind'] == 'human' and info['name'].lower() == handle:
            return principal_id, info['name']
    return None, handle or 'unknown'


def _creator(row, creators, metadata, principals):
    creator_id = creators.get(row['id'])
    if not creator_id:
        legacy_id, name = _legacy_creator(metadata, principals)
        if legacy_id is not None or name != 'unknown' or not row['created_by']:
            return legacy_id, name
        creator_id = row['created_by']
    return creator_id, principal_name(principals, creator_id)


def _run_summary(run):
    result = json_dict(run['result_json'])
    return result.get('summary') or result.get('error')


def _run_cost(run):
    usd = json_dict(run['cost_json']).get('usd')
    return float(usd) if isinstance(usd, (int, float)) else None


def _routine_run(run):
    return last_firing(restamp(run['finished_at'] or run['started_at']), run['state'], _run_summary(run), _run_cost(run))


def _firing_runs(connection, produced_json):
    ids = json_dict(produced_json).get('routine_run_ids')
    if not ids or not table_exists(connection, 'routine_runs'):
        return []
    return connection.execute(
        f"{_RUNS}WHERE id IN ({','.join('?' * len(ids))}) ORDER BY started_at, id", list(ids)).fetchall()


def _aggregate(runs):
    if not runs:
        return None, None, None
    states = {run['state'] for run in runs}
    outcome = ('running' if states & _PENDING else 'failed' if 'failed' in states
               else 'cancelled' if 'cancelled' in states else 'succeeded')
    summary = None
    for run in runs:
        found = _run_summary(run)
        if found and (run['state'] == 'failed' or summary is None):
            summary = found if isinstance(found, str) else json.dumps(found, ensure_ascii=False)[:300]
    costs = [cost for cost in map(_run_cost, runs) if cost is not None]
    return outcome, summary, round(sum(costs), 8) if costs else None


def _last_runs(connection):
    rows = []
    if table_exists(connection, 'routine_runs'):
        rows = connection.execute(f'{_RUNS}ORDER BY started_at DESC, id DESC LIMIT 500').fetchall()
        seen = {row['routine_id'] for row in rows}
        for (routine_id,) in connection.execute('SELECT id FROM routines').fetchall():
            if routine_id not in seen:
                rows += connection.execute(
                    f'{_RUNS}WHERE routine_id=? ORDER BY started_at DESC, id DESC LIMIT 1', (routine_id,)).fetchall()
    latest = {routine_id: _routine_run(row) for routine_id, row in first_by(rows, 'routine_id').items()}
    return add_unclaimed(latest, unclaimed_firings(connection, "s.action_kind = 'script'"))


def _routine_status(row, metadata, archived):
    status, reason = row['status'], None
    if metadata.get('retired'):
        status, reason = 'ended', 'retired'
    elif status == 'paused':
        reason = row['paused_reason']
    elif archived and status != 'ended':
        reason = 'project archived (skipped)'  # until the engine has validated, and so paused, it
    migration = metadata.get('v13_migration')
    if reason is None and isinstance(migration, dict):
        reason = migration.get('reason')
    return status, reason


def _routine_items(connection, now, principals, projects):
    creators, approvals = _provenance(connection, principals)
    latest = _last_runs(connection)
    items = []
    for row in connection.execute(
            'SELECT s.id, s.scope, s.project_id, s.name AS schedule_name, s.created_by, s.updated_at, s.when_json, '
            's.occurrence_count, s.next_at, s.status, s.paused_reason, s.approval_json, '
            'r.name AS routine_name, r.target, r.job_kind, r.timeout_seconds, r.metadata_json '
            "FROM schedules s JOIN routines r ON r.id = s.id WHERE s.action_kind = 'script' "
            'ORDER BY s.created_at, s.id').fetchall():
        metadata, when = json_dict(row['metadata_json']), json_dict(row['when_json'])
        project = project_ref(projects, row['project_id'])
        archived = bool(project and project['archived'])
        status, reason = _routine_status(row, metadata, archived)
        tz_name = when.get('timezone') or 'UTC'
        creator_id, created_by = _creator(row, creators, metadata, principals)
        items.append(make_item(
            id=row['id'], kind='routine', name=row['schedule_name'] or row['routine_name'] or row['id'],
            text=metadata.get('why') or row['job_kind'],
            who=[_system_ref(_TARGETS.get(row['target'], 'System'))], scope=row['scope'], project=project,
            when_words=describe_when(when),
            when_raw={'kind': 'cron', 'schedule': when.get('cron'), 'timezone': tz_name, 'program': row['job_kind'],
                      'target': row['target'], 'timeout_seconds': row['timeout_seconds']},
            timezone=tz_name,
            next_times=(schedule_next_times(row, when, now, tz_name)
                        if status == 'active' and not archived else []),
            status=status, status_reason=reason, created_by=created_by, created_by_id=creator_id,
            approval=resolve_approval(connection, row['approval_json'], principals) or approvals.get(row['id']),
            last_firing=latest.get(row['id']),
            ended_at=restamp(row['updated_at']) if status == 'ended' else None))
    return items


def read_routines(connection, *, now, principals, projects):
    items, history = [], []
    has_schedules = table_exists(connection, 'schedules')
    if has_schedules and table_exists(connection, 'routines'):
        items = _routine_items(connection, now, principals, projects)
    names = {item['id']: item['name'] for item in items}

    def add(row, schedule_id, name, scope, fired_at, outcome, summary, cost):
        history.append(make_history(
            id=row['id'], kind='routine', schedule_id=schedule_id,
            name=names.get(schedule_id) or name or schedule_id, who=[_system_ref('Routine worker')], scope=scope,
            project=project_ref(projects, row['project_id']), fired_at=fired_at, slot=restamp(row['slot']),
            outcome=outcome, summary=summary, cost_usd=cost))

    claimed = set()
    if has_schedules and table_exists(connection, 'schedule_firings'):
        for row in connection.execute(
                'SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, f.produced_ref_json, '
                's.name AS schedule_name, s.scope, s.project_id FROM schedule_firings f '
                "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'script' "
                'ORDER BY f.fired_at DESC, f.id DESC LIMIT ?', (HISTORY_LIMIT,)).fetchall():
            runs = _firing_runs(connection, row['produced_ref_json'])
            claimed.update(run['id'] for run in runs)
            outcome, summary, cost = _aggregate(runs)
            if row['claim_outcome'] != 'claimed' or not outcome:
                outcome = row['claim_outcome']
            add(row, row['schedule_id'], row['schedule_name'], row['scope'],
                restamp(row['fired_at']) or row['fired_at'], outcome, summary or row['detail'], cost)

    if table_exists(connection, 'routine_runs'):
        for row in connection.execute(
                f'{_RUNS}ORDER BY started_at DESC, id DESC LIMIT ?', (HISTORY_LIMIT + len(claimed),)).fetchall():
            if row['id'] not in claimed:
                run = _routine_run(row)
                add(row, row['routine_id'], None, 'project' if row['project_id'] else 'global',
                    run['at'] or row['started_at'], run['outcome'], run['summary'], run['cost_usd'])
    return items, history


def _system_ref(name):
    return {'id': None, 'name': name, 'kind': 'system'}


def _role_holder(connection, role_id, principals):
    if not table_exists(connection, 'agent_profiles', 'principals'):
        return None
    for row in connection.execute(
            'SELECT a.agent_id, a.profile_json FROM agent_profiles a JOIN principals p ON p.id=a.agent_id '
            "WHERE a.status='active' AND p.kind='agent' AND p.active=1 ORDER BY a.agent_id").fetchall():
        profile = json_dict(row['profile_json'])
        if (profile.get('role') or {}).get('id') == role_id and profile.get('scope', 'global') == 'global':
            return principal_ref(principals, row['agent_id'])
    return None


def _agent_run(row):
    at = restamp(row['finished_at'] or row['started_at'] or row['queued_at'])
    return last_firing(at, row['state'], json_dict(row['result_json']).get('summary'))


def _last_digest(connection):
    if not table_exists(connection, 'context_action_digests'):
        return None
    row = connection.execute(
        'SELECT day, part, entry_count, created_at FROM context_action_digests '
        'ORDER BY day DESC, part DESC LIMIT 1').fetchone()
    if row is None:
        return None
    return last_firing(restamp(row['created_at']), 'filed',
                       f"{row['day']} part {row['part']} ({row['entry_count']} actions)")


def _timer(*, cron, timezone, now, who, paused_reason=None, **fields):
    return make_item(
        kind='system', who=[who], scope='global', project=None, when_words=describe_cron(cron),
        when_raw={'kind': 'cron', 'cron': cron, 'timezone': timezone}, timezone=timezone,
        next_times=next_cron_times(cron, timezone, now), status='paused' if paused_reason else 'active',
        status_reason=paused_reason, created_by='system', **fields)


def _agent_timer(agent, holder, last_run, **fields):
    return _timer(who=holder or _system_ref(agent), paused_reason=None if holder else f'no active {agent} agent',
                  last_firing=_agent_run(last_run) if last_run else None, **fields)


def read_system(connection, *, now, operational_tz, principals, environ=None):
    learning_runs, watcher_runs = [], []
    if table_exists(connection, 'experience_runs'):
        # Unlimited: a kind's last run may be older than the history shown.
        learning_runs = connection.execute(
            'SELECT id, kind, state, slot, agent_id, queued_at, started_at, finished_at, result_json '
            'FROM experience_runs ORDER BY queued_at DESC, id DESC').fetchall()
    if table_exists(connection, 'watcher_runs'):
        watcher_runs = connection.execute(
            'SELECT id, state, slot, agent_id, queued_at, started_at, finished_at, result_json '
            'FROM watcher_runs ORDER BY queued_at DESC, id DESC LIMIT ?', (HISTORY_LIMIT,)).fetchall()

    def title(kind):
        return experience_runs_mod.TITLES.get(kind, kind)

    learning_schedules = experience_runs_mod.schedules(environ)
    learning_zone = experience_runs_mod.zone_name(environ)
    holder = _role_holder(connection, LEARNING_APPLIER_ROLE, principals)
    items = [_agent_timer(
        'Learning Applier', holder, next((row for row in learning_runs if row['kind'] == kind), None),
        id=f'experience:{kind}', system_kind='learning_applier', name=f'Learning Applier: {title(kind)}',
        text=f'Scheduled Learning Applier workflow ({title(kind)})', cron=cron, timezone=learning_zone, now=now)
        for kind, cron in learning_schedules.items()]
    watcher = {'system_kind': 'watcher', 'name': 'Watcher: periodic watch'}
    watcher_cron = watcher_runs_mod.cron(environ)
    if watcher_cron:
        items.append(_agent_timer(
            'Watcher', _role_holder(connection, WATCHER_ROLE, principals), watcher_runs[0] if watcher_runs else None,
            id='watcher:watch', text='Periodic watch over the installation', cron=watcher_cron,
            timezone=watcher_runs_mod.zone_name(environ), now=now, **watcher))
    items.append(_timer(
        id='action_digest:daily', system_kind='action_digest', name='Daily Action digest',
        text="Files the previous local day's Actions into Context at 00:15", who=_system_ref('Context digest'),
        cron=ACTION_DIGEST_CRON, timezone=operational_tz, now=now, last_firing=_last_digest(connection)))

    def entry(row, agent, **fields):
        run = _agent_run(row)
        return make_history(
            id=row['id'], kind='system', who=[principal_ref(principals, row['agent_id']) or _system_ref(agent)],
            scope='global', project=None, fired_at=run['at'] or row['queued_at'], slot=restamp(row['slot']),
            outcome=run['outcome'], summary=run['summary'], **fields)

    history = [entry(row, 'Learning Applier', system_kind='learning_applier', schedule_id=f"experience:{row['kind']}",
                     name=f"Learning Applier: {title(row['kind'])}") for row in learning_runs[:HISTORY_LIMIT]]
    history += [entry(row, 'Watcher', schedule_id='watcher:watch', **watcher) for row in watcher_runs]
    return items, history
