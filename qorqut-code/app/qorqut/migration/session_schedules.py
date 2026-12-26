import json

from qorqut_operations.contracts import DomainError, utc_now
from qorqut.migration import _steps
from qorqut.retired_operations import REMOVED
from qorqut.schedules.schema import OWNER, SCHEDULES

NAME = 'session_schedules'
OBJECTS = frozenset()
CHANGED = frozenset({('table', SCHEDULES)})
_KINDS = "action_kind IN ('{}','message','script')"
_EARLIER, _CURRENT, _BOTH = map(_KINDS.format, ('workflow', 'session', "workflow','session"))
# Cards of the internal brief stay the owner's to answer or cancel.
CLOSED_ON_UPGRADE = REMOVED - {'brief_submit'}


def _earlier(definition):
    if definition.count(_CURRENT) != 1:
        raise DomainError('invalid_database', 'The schedules table does not allow session schedules')
    return definition.replace(_CURRENT, _EARLIER)


def strip(contribution):
    return _steps.with_earlier(contribution, OWNER, SCHEDULES, _earlier)


def _close_removed_cards(connection):
    names = sorted(CLOSED_ON_UPGRADE)
    error = json.dumps({'code': 'tool_replaced', 'message': 'the tool was replaced; ask again', 'retryable': False})
    for (identity,) in connection.execute("SELECT id FROM signoffs WHERE state='pending' AND operation_name IN "
                                          f"({','.join('?' * len(names))}) ORDER BY id", names).fetchall():
        sequence = connection.execute("UPDATE change_sequences SET value=value+1 WHERE name='signoffs' RETURNING value").fetchone()[0]
        connection.execute(
            "UPDATE signoffs SET state='conflicted', status_revision=status_revision+1, updated_sequence=?, updated_at=?, "
            "error_json=?, execution_json=json_set(execution_json, '$.error', json(?)) WHERE id=?",
            (sequence, utc_now(), error, error, identity))


def _refuse_open_runs(connection):
    """Only a session or the Learning Applier can finish a run after this step, so one that a worker still has stops it."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_runs'").fetchone():
        return
    sessions = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
    open_runs = connection.execute(
        "SELECT count(*) FROM workflow_runs WHERE state IN ('queued','running') AND agent_id NOT IN (SELECT agent_id "
        "FROM agent_profiles WHERE json_extract(profile_json,'$.role.id')='learning-applier')"
        + (' AND id NOT IN (SELECT id FROM sessions)' if sessions else '')).fetchone()[0]
    if open_runs:
        raise DomainError('upgrade_refused', f'{open_runs} workflow run(s) are queued or running on a worker, and a worker can no longer '
                          'finish one after this upgrade. Let them finish (or cancel them), then upgrade again.')


def _compact(value):
    # Not ``_steps.text``: these rows were always stored with non-ASCII characters escaped.
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _of_kind(connection, kind, columns):
    """``columns`` ends with action_ref_json and legacy_ref; both come decoded."""
    return [(*others, json.loads(action), json.loads(legacy) if legacy else {}) for *others, action, legacy in connection.execute(
        f"SELECT {columns} FROM {SCHEDULES} WHERE action_kind='{kind}'").fetchall()]


def _update(connection, kind, identity, action, legacy):
    connection.execute(f"UPDATE {SCHEDULES} SET action_kind='{kind}', action_ref_json=?, legacy_ref=? WHERE id=?",
                       (_compact(action), _compact(legacy) if legacy else None, identity))


def forward(connection, objects):
    _refuse_open_runs(connection)
    final = objects[('table', SCHEDULES)][1]
    # A row has to satisfy the stored definition, so both kinds are allowed while the rows change.
    _steps.store(connection, SCHEDULES, final.replace(_CURRENT, _BOTH), 'schedules')
    for identity, _, action, legacy in _of_kind(connection, 'workflow', 'id, name, action_ref_json, legacy_ref'):
        workflow = action['workflow_ref']
        start = {'title': workflow.rsplit('/', 1)[-1] or 'Scheduled session', 'type': 'general', 'workflow': workflow,
                 'toolkits': [workflow.split('/', 1)[0]]}
        if action.get('arguments'):
            start['arguments'] = action['arguments']
        _update(connection, 'session', identity, start, {**legacy, 'agent_id': action['agent_id']})
    _steps.store(connection, SCHEDULES, final, 'schedules')
    _close_removed_cards(connection)


def _restorable(action, legacy):
    return legacy.get('agent_id') is not None and bool(action.get('workflow'))


def backward(connection):
    earlier = _earlier(_steps.stored(connection, SCHEDULES))
    _steps.store(connection, SCHEDULES, earlier.replace(_EARLIER, _BOTH), 'schedules')
    for identity, action, legacy in _of_kind(connection, 'session', 'id, action_ref_json, legacy_ref'):
        if _restorable(action, legacy):
            agent = legacy.pop('agent_id')
            _update(connection, 'workflow', identity, {'workflow_ref': action['workflow'], 'agent_id': agent,
                                                       'arguments': action.get('arguments') or {}}, legacy)
        else:
            connection.execute('UPDATE sessions SET schedule_id=NULL WHERE schedule_id=?', (identity,))
            connection.execute(f'DELETE FROM {SCHEDULES} WHERE id=?', (identity,))
    _steps.store(connection, SCHEDULES, earlier, 'schedules')


def held_rows(connection):
    """The session schedules that have no worker to go back to."""
    return sum(not _restorable(action, legacy) for action, legacy in _of_kind(connection, 'session', 'action_ref_json, legacy_ref'))
