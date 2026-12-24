"""Offline export and removal of Task plans (``tasks.fields_json`` keys and agentic ``task-plan`` engine runs).

Other installs may hold Tasks with ``plan``, ``plan_template``, or ``queue_rank`` inside ``tasks.fields_json.$task``,
or Task-plan engine runs in the agentic workflow store (``workflow_ref = 'task-plan'``). Before stripping those keys and
removing those runs, this step exports them to ``<instance_root>/archive/task-plans-<YYYYMMDD>/`` as JSON (built as
``.partial`` and renamed atomically).

Nothing else is touched: ``tasks.worker_ids_json``, ``relationships`` (Task holders), ``workflow_runs`` and engine runs of
saved workflows (sessions), and saved workflows in the authoring tree all stay intact. No tables or columns are dropped.

When there is nothing to archive and nothing to strip, it logs that and skips without requiring ``paths``. When there is
anything to archive, missing ``paths`` or an unwritable archive refuses before any database change.
"""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3

from qorqut_operations.contracts import DomainError, utc_now

from qorqut.migration.retire_permanent_workers import archive_path

_LOGGER = logging.getLogger(__name__)

ARCHIVE_DIRECTORY = 'archive'
ARCHIVE_PREFIX = 'task-plans-'
AGENTIC_DB_NAME = 'state.sqlite3'
PLAN_REF = 'task-plan'
TASK_KEY = '$task'
PLAN_KEYS = ('plan', 'plan_template', 'queue_rank')
DELIVERY_OUTCOME = 'task plans removed'
REFUSAL = 'Run the offline upgrade command; this step needs the instance paths to archive the Task plans.'

# Defaults of the retained ``$task`` typed attributes (independent of ``tasks/types.py``).
_RETAINED_DEFAULTS = {
    'task_type': 'task',
    'overview': '',
    'email_conversation_id': None,
    'customer_kind': None,
    'customer_state': '',
    'customer_profile': {},
    'status_line': '',
    'next_step': '',
    'record_type': None,
}


def _json_value(value):
    if isinstance(value, bytes):
        return {'$base64': base64.b64encode(value).decode('ascii')}
    return value


def _rows(connection, sql, parameters=()):
    cursor = connection.execute(sql, parameters)
    names = [column[0] for column in cursor.description]
    return [{name: _json_value(value) for name, value in zip(names, row)} for row in cursor.fetchall()]


def _tables(connection):
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _agentic_db_path(paths):
    runtime = getattr(paths, 'agentic_runtime', None)
    if runtime is None:
        return None
    db_path = Path(runtime) / AGENTIC_DB_NAME
    return db_path if db_path.is_file() else None


def _inspect_tasks(connection):
    if 'tasks' not in _tables(connection):
        return []
    found = []
    cursor = connection.execute('SELECT project_id, id, title, status, fields_json FROM tasks ORDER BY project_id, id')
    for project_id, task_id, title, status, raw_fields in cursor:
        try:
            fields = json.loads(raw_fields or '{}')
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict):
            continue
        typed = fields.get(TASK_KEY)
        if not isinstance(typed, dict):
            continue
        values = {key: typed[key] for key in PLAN_KEYS if key in typed}
        if not values:
            continue
        found.append({
            'task_id': task_id,
            'project_id': project_id,
            'title': title,
            'status': status,
            'values': values,
        })
    return found


def _inspect_agentic_runs(paths):
    db_path = _agentic_db_path(paths)
    if db_path is None:
        return [], []
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=30.0)) as conn:
        present = _tables(conn)
        if 'runs' not in present:
            return [], []
        run_rows = _rows(conn, 'SELECT * FROM runs WHERE workflow_ref=? ORDER BY created_at, run_id', (PLAN_REF,))
        run_ids = {row['run_id'] for row in run_rows}
        exported_runs = []
        for run in run_rows:
            run_id = run['run_id']
            attempts = (_rows(conn, 'SELECT * FROM run_attempts WHERE run_id=? ORDER BY attempt_id', (run_id,))
                        if 'run_attempts' in present else [])
            invocation_ids = sorted({item['invocation_id'] for item in attempts if item.get('invocation_id')})
            invocations = []
            if invocation_ids and 'invocations' in present:
                invocations = _rows(
                    conn,
                    'SELECT * FROM invocations WHERE invocation_id IN (SELECT value FROM json_each(?)) '
                    'ORDER BY started_at, invocation_id',
                    (json.dumps(invocation_ids),),
                )
            ops = []
            if 'workflow_ops' in present:
                ops = _rows(
                    conn,
                    "SELECT * FROM workflow_ops WHERE scope=? OR (scope='start' AND json_extract(result,'$.run.run_id')=?) "
                    'ORDER BY created_at, scope, operation_id',
                    (run_id, run_id),
                )
            exported_runs.append({
                'run': run,
                'arguments': (_rows(conn, 'SELECT * FROM run_arguments WHERE run_id=? ORDER BY name', (run_id,))
                              if 'run_arguments' in present else []),
                'steps': (_rows(conn, 'SELECT * FROM run_steps WHERE run_id=? ORDER BY step_id', (run_id,))
                          if 'run_steps' in present else []),
                'attempts': attempts,
                'events': (_rows(conn, 'SELECT * FROM run_events WHERE run_id=? ORDER BY ordinal', (run_id,))
                           if 'run_events' in present else []),
                'workflow_ops': ops,
                'invocations': invocations,
            })
        orphaned_start_ops = []
        if 'workflow_ops' in present:
            for op in _rows(
                conn,
                "SELECT * FROM workflow_ops WHERE scope='start' AND operation_id LIKE 'plan-%' "
                'ORDER BY created_at, operation_id',
            ):
                result = None
                if op.get('result'):
                    try:
                        result = json.loads(op['result'])
                    except (TypeError, ValueError):
                        result = None
                run_obj = result.get('run') if isinstance(result, dict) else None
                run_id = run_obj.get('run_id') if isinstance(run_obj, dict) else None
                workflow_ref = run_obj.get('workflow_ref') if isinstance(run_obj, dict) else None
                if run_id in run_ids:
                    continue
                if op.get('result') is None or workflow_ref == PLAN_REF:
                    orphaned_start_ops.append(op)
        return exported_runs, orphaned_start_ops


def _count_pending_deliveries(connection):
    if not {'inbox_events', 'inbox_deliveries'} <= _tables(connection):
        return 0
    return connection.execute(
        "SELECT count(*) FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
        "WHERE d.acknowledged_at IS NULL AND e.source_type='tasks' AND e.event_type LIKE '%plan_step_submitted%'"
    ).fetchone()[0]


def inspect(connection, paths=None):
    """Read-only inspection of Task-plan state in ``connection`` and the agentic workflow store."""
    tasks = _inspect_tasks(connection)
    runs, orphaned_start_ops = _inspect_agentic_runs(paths)
    pending_deliveries = _count_pending_deliveries(connection)
    return {
        'tasks': tasks,
        'runs': runs,
        'orphaned_start_ops': orphaned_start_ops,
        'pending_deliveries': pending_deliveries,
    }


def _needs_archive(report):
    return bool(report['tasks'] or report['runs'] or report['orphaned_start_ops'])


def places(paths, update):
    """Every folder that ``run(update=update)`` can leave in the instance; none of them exists yet."""
    archive = archive_path(paths, ARCHIVE_PREFIX, None, update)
    return [archive, Path(str(archive) + '.partial')]


def _sums(directory):
    lines = []
    for root, _, names in os.walk(directory):
        for name in sorted(names):
            path = Path(root) / name
            relative = path.relative_to(directory).as_posix()
            if relative == 'SHA256SUMS':
                continue
            digest = hashlib.sha256()
            with open(path, 'rb') as stream:
                for block in iter(lambda: stream.read(1 << 20), b''):
                    digest.update(block)
            lines.append(f'{digest.hexdigest()}  {relative}')
    return '\n'.join(sorted(lines, key=lambda line: line.split('  ', 1)[1])) + '\n'


def _readme(counts):
    lines = [
        '# Task plans archive',
        '',
        'Written by the Qorqbot upgrade that removed tasks_delegate and Task step plans. Nothing in it is needed to run Qorqbot.',
        '',
        '- `task_plans.json`: every Task that held `plan`, `plan_template`, or `queue_rank` in `fields_json.$task`.',
        '- `task_plan_runs.json`: every `task-plan` engine run exported from the agentic workflow store.',
        '- `SHA256SUMS`: checksums of every file in this archive.',
        '',
        '## Counts',
        '',
    ]
    for name, value in counts.items():
        lines.append(f'- {name}: {value}')
    return '\n'.join(lines) + '\n'


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')


def _build_archive(paths, report, stamp, update=None):
    archive = archive_path(paths, ARCHIVE_PREFIX, stamp, update)
    partial = Path(str(archive) + '.partial')
    counts = {
        'tasks': len(report['tasks']),
        'runs': len(report['runs']),
        **({'orphaned_start_ops': len(report['orphaned_start_ops'])} if report['orphaned_start_ops'] else {}),
    }
    try:
        partial.mkdir(parents=True)
        _write_json(partial / 'task_plans.json', report['tasks'])
        _write_json(partial / 'task_plan_runs.json', report['runs'])
        if report['orphaned_start_ops']:
            _write_json(partial / 'orphaned_start_ops.json', report['orphaned_start_ops'])
        (partial / 'README.md').write_text(_readme(counts), encoding='utf-8')
        (partial / 'SHA256SUMS').write_text(_sums(partial), encoding='utf-8')
        os.rename(partial, archive)
    except BaseException as error:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(error, (OSError, ValueError)):
            raise DomainError('upgrade_refused', f'The archive of the Task plans could not be written ({error}); no changes made.') from error
        raise
    return archive


def _strip_task_fields(connection, tasks, stamp):
    stripped = 0
    for item in tasks:
        row = connection.execute(
            'SELECT fields_json FROM tasks WHERE project_id IS ? AND id=?',
            (item['project_id'], item['task_id']),
        ).fetchone()
        if row is None:
            continue
        fields = json.loads(row[0] or '{}')
        typed = fields.get(TASK_KEY)
        if not isinstance(typed, dict):
            continue
        removed = False
        for key in PLAN_KEYS:
            if key in typed:
                del typed[key]
                removed = True
        if not removed:
            continue
        if not typed or all(key in _RETAINED_DEFAULTS and value == _RETAINED_DEFAULTS[key] for key, value in typed.items()):
            del fields[TASK_KEY]
        connection.execute(
            'UPDATE tasks SET fields_json=?, revision=revision+1, updated_at=? WHERE project_id IS ? AND id=?',
            (json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':')), stamp,
             item['project_id'], item['task_id']),
        )
        stripped += 1
    return stripped


def _settle_step_deliveries(connection, stamp):
    if not {'inbox_events', 'inbox_deliveries'} <= _tables(connection):
        return 0
    return connection.execute(
        "UPDATE inbox_deliveries SET acknowledged_at=?, outcome=COALESCE(outcome, ?) "
        "WHERE acknowledged_at IS NULL AND event_id IN ("
        "SELECT id FROM inbox_events WHERE source_type='tasks' AND event_type LIKE '%plan_step_submitted%')",
        (stamp, DELIVERY_OUTCOME),
    ).rowcount


def _delete_agentic_runs(paths, report):
    run_ids = [entry['run']['run_id'] for entry in report['runs']]
    orphan_ops = [op['operation_id'] for op in report['orphaned_start_ops']]
    if not run_ids and not orphan_ops:
        return None
    db_path = _agentic_db_path(paths)
    if db_path is None:
        return None
    conn = sqlite3.connect(db_path.as_uri() + '?mode=rw', uri=True, timeout=30.0, isolation_level=None)
    try:
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('BEGIN IMMEDIATE')
        present = _tables(conn)
        if run_ids:
            run_ids_json = json.dumps(run_ids)
            for table in ('run_arguments', 'run_steps', 'run_attempts', 'run_events'):
                if table in present:
                    conn.execute(f'DELETE FROM "{table}" WHERE run_id IN (SELECT value FROM json_each(?))', (run_ids_json,))
            if 'workflow_ops' in present:
                conn.execute('DELETE FROM workflow_ops WHERE scope IN (SELECT value FROM json_each(?))', (run_ids_json,))
                conn.execute(
                    "DELETE FROM workflow_ops WHERE scope='start' "
                    "AND json_extract(result,'$.run.run_id') IN (SELECT value FROM json_each(?))",
                    (run_ids_json,),
                )
            if 'runs' in present:
                conn.execute('DELETE FROM runs WHERE run_id IN (SELECT value FROM json_each(?))', (run_ids_json,))
        if orphan_ops and 'workflow_ops' in present:
            conn.execute(
                "DELETE FROM workflow_ops WHERE scope='start' AND operation_id IN (SELECT value FROM json_each(?))",
                (json.dumps(orphan_ops),),
            )
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        conn.close()
        raise
    return conn


class TaskPlansRemoval:
    """Commits the agentic store deletion after the operations DB commits, or rolls back and discards the archive."""

    def __init__(self, archive=None, summary=None, agentic_conn=None):
        self.archive = archive
        self.summary = summary or {}
        self._agentic_conn = agentic_conn

    def finish(self):
        if self._agentic_conn is not None:
            conn, self._agentic_conn = self._agentic_conn, None
            try:
                if conn.in_transaction:
                    conn.execute('COMMIT')
            finally:
                conn.close()

    def discard(self):
        if self._agentic_conn is not None:
            conn, self._agentic_conn = self._agentic_conn, None
            try:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
            finally:
                conn.close()
        if self.archive:
            shutil.rmtree(self.archive, ignore_errors=True)


def run(connection, paths=None, *, now=None, update=None):
    """Export Task-plan fields and engine runs to the archive, then strip/remove them. Caller owns ``connection``'s transaction.
    An ``update`` of the installed app names the archive after its version, so its updater knows the name before (``places``)."""
    stamp = now or utc_now()
    report = inspect(connection, paths)
    archive = None
    if _needs_archive(report):
        if getattr(paths, 'instance_root', None) is None:
            raise DomainError('upgrade_refused', REFUSAL)
        archive = _build_archive(paths, report, stamp, update)
    else:
        _LOGGER.info('Task-plan removal: nothing to archive')
    agentic_conn = None
    try:
        stripped = _strip_task_fields(connection, report['tasks'], stamp)
        settled = _settle_step_deliveries(connection, stamp)
        agentic_conn = _delete_agentic_runs(paths, report)
    except BaseException:
        if agentic_conn is not None:
            try:
                if agentic_conn.in_transaction:
                    agentic_conn.execute('ROLLBACK')
            finally:
                agentic_conn.close()
        if archive:
            shutil.rmtree(archive, ignore_errors=True)
        raise
    summary = {
        'archived': archive is not None,
        'archive': str(archive) if archive else None,
        'tasks': stripped,
        'runs': len(report['runs']),
        'orphaned_start_ops': len(report['orphaned_start_ops']),
        'settled_deliveries': settled,
    }
    return TaskPlansRemoval(archive, summary, agentic_conn)
