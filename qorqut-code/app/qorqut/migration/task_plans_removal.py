from contextlib import closing
import json
import logging
from pathlib import Path
import shutil
import sqlite3

from qorqut_operations.contracts import DomainError, utc_now
from qorqut.migration import _upgrade_archive

_LOGGER = logging.getLogger(__name__)
_REFUSAL = 'Run the offline upgrade command; this step needs the instance paths to archive the Task plans.'
_PREFIX = 'task-plans-'
_PLAN_KEYS = ('plan', 'plan_template', 'queue_rank')
# A ``$task`` object that says no more than this is removed whole.
_DEFAULTS = {'task_type': 'task', 'overview': '', 'email_conversation_id': None, 'customer_kind': None, 'customer_state': '',
             'customer_profile': {}, 'status_line': '', 'next_step': '', 'record_type': None}
_IN = 'IN (SELECT value FROM json_each(?))'


def _rows(connection, sql, *parameters):
    return [_upgrade_archive.recoverable(row) for row in _upgrade_archive.rows(connection, sql, parameters)]


def _planned_tasks(connection):
    if 'tasks' not in _upgrade_archive.tables(connection):
        return []
    found = []
    for project, identity, title, status, raw in connection.execute(
            'SELECT project_id, id, title, status, fields_json FROM tasks ORDER BY project_id, id'):
        try:
            fields = json.loads(raw or '{}')
        except (TypeError, ValueError):
            continue
        typed = fields.get('$task') if isinstance(fields, dict) else None
        values = {key: typed[key] for key in _PLAN_KEYS if key in typed} if isinstance(typed, dict) else None
        if values:
            found.append({'task_id': identity, 'project_id': project, 'title': title, 'status': status, 'values': values})
    return found


def _engine_store(paths):
    runtime = getattr(paths, 'agentic_runtime', None)
    store = runtime is not None and Path(runtime) / 'state.sqlite3'
    return store if store and store.is_file() else None


def _connect(store, mode, **options):
    return sqlite3.connect(f'{store.as_uri()}?mode={mode}', uri=True, timeout=30.0, **options)


def _engine_run(connection, present, run):
    identity = run['run_id']

    def of_run(table, order):
        return _rows(connection, f'SELECT * FROM {table} WHERE run_id=? ORDER BY {order}', identity) if table in present else []
    # The queries run in the order written here, which is not that of the keys of the export.
    attempts = of_run('run_attempts', 'attempt_id')
    called = sorted({item['invocation_id'] for item in attempts if item.get('invocation_id')})
    invocations = _rows(connection, f'SELECT * FROM invocations WHERE invocation_id {_IN} ORDER BY started_at, invocation_id',
                        json.dumps(called)) if called and 'invocations' in present else []
    operations = _rows(connection, "SELECT * FROM workflow_ops WHERE scope=? OR (scope='start' "
                                   "AND json_extract(result,'$.run.run_id')=?) ORDER BY created_at, scope, operation_id",
                       identity, identity) if 'workflow_ops' in present else []
    return {
        'run': run, 'arguments': of_run('run_arguments', 'name'), 'steps': of_run('run_steps', 'step_id'), 'attempts': attempts,
        'events': of_run('run_events', 'ordinal'), 'workflow_ops': operations, 'invocations': invocations}


def _orphaned(operation, runs):
    """A start of a plan that never came to a run which is exported with it."""
    try:
        run = json.loads(operation.get('result') or 'null')['run']
        identity, workflow = run.get('run_id'), run.get('workflow_ref')
    except (TypeError, ValueError, KeyError, AttributeError):
        identity = workflow = None
    return identity not in runs and (operation.get('result') is None or workflow == 'task-plan')


def _engine_runs(paths):
    store = _engine_store(paths)
    if store is None:
        return [], []
    with closing(_connect(store, 'ro')) as connection:
        present = _upgrade_archive.tables(connection)
        if 'runs' not in present:
            return [], []
        runs = [_engine_run(connection, present, run) for run in _rows(
            connection, 'SELECT * FROM runs WHERE workflow_ref=? ORDER BY created_at, run_id', 'task-plan')]
        known = {item['run']['run_id'] for item in runs}
        starts = _rows(connection, "SELECT * FROM workflow_ops WHERE scope='start' AND operation_id LIKE 'plan-%' "
                                   'ORDER BY created_at, operation_id') if 'workflow_ops' in present else []
        return runs, [operation for operation in starts if _orphaned(operation, known)]


def _has_inbox(connection):
    return {'inbox_events', 'inbox_deliveries'} <= _upgrade_archive.tables(connection)


def inspect(connection, paths=None):
    tasks, (runs, orphans) = _planned_tasks(connection), _engine_runs(paths)
    pending = connection.execute(
        'SELECT count(*) FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id WHERE d.acknowledged_at IS NULL '
        "AND e.source_type='tasks' AND e.event_type LIKE '%plan_step_submitted%'").fetchone()[0] if _has_inbox(connection) else 0
    return {'tasks': tasks, 'runs': runs, 'orphaned_start_ops': orphans, 'pending_deliveries': pending}


def places(paths, update):
    """What ``run(update=update)`` can leave in the instance."""
    return _upgrade_archive.places(paths, _PREFIX, update)


def _build_archive(paths, report, stamp, update):
    archive = _upgrade_archive.folder(paths, _PREFIX, stamp, update)
    files = {'tasks': 'task_plans.json', 'runs': 'task_plan_runs.json'}
    if report['orphaned_start_ops']:
        files['orphaned_start_ops'] = 'orphaned_start_ops.json'
    with _upgrade_archive.building(archive, 'Task plans') as partial:
        for name, file in files.items():
            _upgrade_archive.write_json(partial / file, report[name], ensure_ascii=False)
        (partial / 'README.md').write_text('''# Task plans archive

Written by the Qorqbot upgrade that removed tasks_delegate and Task step plans. Nothing in it is needed to run Qorqbot.

- `task_plans.json`: every Task that held `plan`, `plan_template`, or `queue_rank` in `fields_json.$task`.
- `task_plan_runs.json`: every `task-plan` engine run exported from the agentic workflow store.
- `SHA256SUMS`: checksums of every file in this archive.

## Counts

''' + ''.join(f'- {name}: {len(report[name])}\n' for name in files), encoding='utf-8')
    return archive


def _strip_tasks(connection, tasks, stamp):
    stripped = 0
    for task in tasks:
        key = task['project_id'], task['task_id']
        row = connection.execute('SELECT fields_json FROM tasks WHERE project_id IS ? AND id=?', key).fetchone()
        fields = json.loads(row[0] or '{}') if row else {}
        typed = fields.get('$task')
        if not isinstance(typed, dict) or typed.keys().isdisjoint(_PLAN_KEYS):
            continue
        fields['$task'] = left = {name: value for name, value in typed.items() if name not in _PLAN_KEYS}
        if all(name in _DEFAULTS and value == _DEFAULTS[name] for name, value in left.items()):
            del fields['$task']
        connection.execute('UPDATE tasks SET fields_json=?, revision=revision+1, updated_at=? WHERE project_id IS ? AND id=?',
                           (json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':')), stamp, *key))
        stripped += 1
    return stripped


def _settle_deliveries(connection, stamp):
    if not _has_inbox(connection):
        return 0
    return connection.execute('UPDATE inbox_deliveries SET acknowledged_at=?, outcome=COALESCE(outcome, ?) '
                              "WHERE acknowledged_at IS NULL AND event_id IN (SELECT id FROM inbox_events WHERE source_type='tasks' "
                              "AND event_type LIKE '%plan_step_submitted%')", (stamp, 'task plans removed')).rowcount


def _delete_runs(paths, report):
    """The connection to the engine's store with the deletion still uncommitted, None when there is nothing to delete."""
    runs = json.dumps([entry['run']['run_id'] for entry in report['runs']])
    orphans = json.dumps([operation['operation_id'] for operation in report['orphaned_start_ops']])
    store = _engine_store(paths)
    if store is None or runs == orphans == '[]':
        return None
    connection = _connect(store, 'rw', isolation_level=None)
    try:
        connection.execute('PRAGMA busy_timeout = 30000')
        connection.execute('PRAGMA foreign_keys = ON')
        connection.execute('BEGIN IMMEDIATE')
        present = _upgrade_archive.tables(connection)
        deletions = [(f'"{table}"', f'run_id {_IN}', runs) for table in ('run_arguments', 'run_steps', 'run_attempts', 'run_events')]
        deletions += [('workflow_ops', f'scope {_IN}', runs),
                      ('workflow_ops', f"scope='start' AND json_extract(result,'$.run.run_id') {_IN}", runs),
                      ('runs', f'run_id {_IN}', runs),
                      ('workflow_ops', f"scope='start' AND operation_id {_IN}", orphans)]
        for table, where, identities in deletions:
            if table.strip('"') in present and identities != '[]':
                connection.execute(f'DELETE FROM {table} WHERE {where}', (identities,))
    except BaseException:
        _close(connection, 'ROLLBACK')
        raise
    return connection


def _close(connection, how):
    try:
        if connection.in_transaction:
            connection.execute(how)
    finally:
        connection.close()


class TaskPlansRemoval:
    """What is left to do once the operations store is committed (``finish``) or rolled back (``discard``)."""

    def __init__(self, archive=None, summary=None, engine=None):
        self.archive, self.summary, self._engine = archive, summary or {}, engine

    def _settle(self, how):
        engine, self._engine = self._engine, None
        if engine is not None:
            _close(engine, how)

    def finish(self):
        self._settle('COMMIT')

    def discard(self):
        self._settle('ROLLBACK')
        if self.archive:
            shutil.rmtree(self.archive, ignore_errors=True)


def run(connection, paths=None, *, now=None, update=None):
    """The caller owns the transaction, and calls ``finish`` on the result after its commit or ``discard`` after a failure.
    ``update`` is as for ``upgrade.apply``."""
    stamp = now or utc_now()
    report, archive = inspect(connection, paths), None
    if report['tasks'] or report['runs'] or report['orphaned_start_ops']:
        if getattr(paths, 'instance_root', None) is None:
            raise DomainError('upgrade_refused', _REFUSAL)
        archive = _build_archive(paths, report, stamp, update)
    else:
        _LOGGER.info('Task-plan removal: nothing to archive')
    try:
        stripped, settled = _strip_tasks(connection, report['tasks'], stamp), _settle_deliveries(connection, stamp)
        engine = _delete_runs(paths, report)
    except BaseException:
        if archive:
            shutil.rmtree(archive, ignore_errors=True)
        raise
    return TaskPlansRemoval(archive, {
        'archived': archive is not None, 'archive': str(archive) if archive else None, 'tasks': stripped, 'runs': len(report['runs']),
        'orphaned_start_ops': len(report['orphaned_start_ops']), 'settled_deliveries': settled}, engine)
