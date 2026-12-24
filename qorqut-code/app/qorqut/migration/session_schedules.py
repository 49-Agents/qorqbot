"""A schedule's work is a session, not a workflow on a worker: the ``workflow`` action kind becomes ``session``.

It adds no object: it changes the stored definition of ``schedules``, whose ``action_kind`` check lists ``session`` where it
listed ``workflow``. The definition is replaced the way the other changes of a stored definition are (``rule_checks``), in
three steps, because a row must satisfy the definition it is stored under: the definition that allows both kinds, the rows,
and the build's own definition.

Every ``workflow`` schedule becomes a ``session`` schedule with the same workflow, arguments, name, timing and state. Its saved
start is ``{title, type: 'general', workflow, arguments, toolkits}``: the title is the workflow's own id, the type is the
built-in ``general``, and the toolkits are the workflow's package (the model is the default of the model list). The worker it
named is kept in the row's ``legacy_ref`` (as ``agent_id``), which is what reverting uses to put the row back.

Reverting puts each such row back as a ``workflow`` schedule on that worker. A session schedule made later has no worker: it
cannot be a workflow schedule, so reverting removes it (the sessions it started keep their rows, unlinked from it). The ordered
upgrade counts those as held rows and refuses to revert while any exist unless told to discard them.
"""
from __future__ import annotations

from dataclasses import replace
import json

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.schedules.schema import OWNER, SCHEDULES
from qorqut.retired_operations import REMOVED

NAME = 'session_schedules'
OBJECTS = frozenset()
# The one object whose definition differs between the states on either side of this transform.
CHANGED = frozenset({('table', SCHEDULES)})
EARLIER_KINDS = "action_kind IN ('workflow','message','script')"
CURRENT_KINDS = "action_kind IN ('session','message','script')"
BOTH_KINDS = "action_kind IN ('workflow','session','message','script')"
TITLE_FALLBACK = 'Scheduled session'
# Internal brief cards remain the owner's to answer or cancel, including during older schedule upgrades.
CLOSED_ON_UPGRADE = REMOVED - {"brief_submit"}


def _is_table(sql):
    return sql.lstrip().startswith(f'CREATE TABLE {SCHEDULES} (')


def _earlier(definition):
    if definition.count(CURRENT_KINDS) != 1:
        raise DomainError('invalid_database', 'The schedules table does not allow session schedules')
    return definition.replace(CURRENT_KINDS, EARLIER_KINDS)


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution, schema=tuple(_earlier(sql) if _is_table(sql) else sql for sql in contribution.schema))


def _replace(connection, definition):
    """Store ``definition`` for the table and have SQLite read it. The caller owns the transaction."""
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        replaced = connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
                                      (definition, SCHEDULES)).rowcount
    finally:
        # Off before the schema is read again: while it is on, SQLite tolerates a definition it cannot parse.
        connection.execute('PRAGMA writable_schema=OFF')
    if replaced != 1:
        raise DomainError('invalid_database', 'The schedules table definition could not be replaced; no changes made')
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{SCHEDULES}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored schedules do not satisfy the replaced definition; no changes made')


def _stored(connection):
    return connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (SCHEDULES,)).fetchone()[0]


def _close_removed_cards(connection):
    """Close pending approvals that cannot be applied after the upgrade, preserving their proposal and history."""
    placeholders = ','.join('?' for _ in CLOSED_ON_UPGRADE)
    rows = connection.execute(f"SELECT id FROM signoffs WHERE state='pending' AND operation_name IN ({placeholders}) ORDER BY id",
                              tuple(sorted(CLOSED_ON_UPGRADE))).fetchall()
    error = json.dumps({'code': 'tool_replaced', 'message': 'the tool was replaced; ask again', 'retryable': False})
    for (identity,) in rows:
        sequence = connection.execute("UPDATE change_sequences SET value=value+1 WHERE name='signoffs' RETURNING value").fetchone()[0]
        connection.execute("UPDATE signoffs SET state='conflicted', status_revision=status_revision+1, updated_sequence=?, "
                           "updated_at=?, error_json=?, execution_json=json_set(execution_json, '$.error', json(?)) WHERE id=?",
                           (sequence, utc_now(), error, error, identity))


def _refuse_runs_in_flight(connection):
    """A workflow run that is queued or running on a worker cannot be finished after this release (only a session, or the Learning
    Applier, is given a run), and its schedule no longer exists to supersede it: wait until none is open, then upgrade."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_runs'").fetchone() is None:
        return
    sessions = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone() is not None
    where = ("state IN ('queued','running') AND agent_id NOT IN (SELECT agent_id FROM agent_profiles "
             "WHERE json_extract(profile_json,'$.role.id')='learning-applier')"
             + (' AND id NOT IN (SELECT id FROM sessions)' if sessions else ''))
    open_runs = connection.execute(f'SELECT count(*) FROM workflow_runs WHERE {where}').fetchone()[0]
    if open_runs:
        raise DomainError('upgrade_refused', f'{open_runs} workflow run(s) are queued or running on a worker, and a worker can no '
                                             'longer finish one after this upgrade. Let them finish (or cancel them), then upgrade again.')


def forward(connection, objects):
    """Make every workflow schedule a session schedule, and store the compiled definition. The caller owns the transaction."""
    _refuse_runs_in_flight(connection)
    final = objects[('table', SCHEDULES)][1]
    _replace(connection, final.replace(CURRENT_KINDS, BOTH_KINDS))
    rows = connection.execute(f"SELECT id, name, action_ref_json, legacy_ref FROM {SCHEDULES} WHERE action_kind='workflow'").fetchall()
    for identity, name, action_text, legacy_text in rows:
        action = json.loads(action_text)
        reference = action['workflow_ref']
        start = {'title': reference.rsplit('/', 1)[-1] or TITLE_FALLBACK, 'type': 'general', 'workflow': reference,
                 'toolkits': [reference.split('/', 1)[0]]}
        if action.get('arguments'):
            start['arguments'] = action['arguments']
        legacy = json.loads(legacy_text) if legacy_text else {}
        legacy['agent_id'] = action['agent_id']
        connection.execute(f"UPDATE {SCHEDULES} SET action_kind='session', action_ref_json=?, legacy_ref=? WHERE id=?",
                           (json.dumps(start, sort_keys=True, separators=(',', ':')),
                            json.dumps(legacy, sort_keys=True, separators=(',', ':')), identity))
    _replace(connection, final)
    _close_removed_cards(connection)


def backward(connection):
    """The inverse of ``forward``. The caller owns the transaction and decides whether the schedules it cannot restore may go."""
    earlier = _earlier(_stored(connection))
    _replace(connection, earlier.replace(EARLIER_KINDS, BOTH_KINDS))
    rows = connection.execute(f"SELECT id, action_ref_json, legacy_ref FROM {SCHEDULES} WHERE action_kind='session'").fetchall()
    for identity, action_text, legacy_text in rows:
        action = json.loads(action_text)
        legacy = json.loads(legacy_text) if legacy_text else {}
        agent_id = legacy.pop('agent_id', None)
        if agent_id is None or not action.get('workflow'):
            connection.execute('UPDATE sessions SET schedule_id=NULL WHERE schedule_id=?', (identity,))
            connection.execute(f'DELETE FROM {SCHEDULES} WHERE id=?', (identity,))
            continue
        old = {'workflow_ref': action['workflow'], 'agent_id': agent_id, 'arguments': action.get('arguments') or {}}
        connection.execute(f"UPDATE {SCHEDULES} SET action_kind='workflow', action_ref_json=?, legacy_ref=? WHERE id=?",
                           (json.dumps(old, sort_keys=True, separators=(',', ':')),
                            json.dumps(legacy, sort_keys=True, separators=(',', ':')) if legacy else None, identity))
    _replace(connection, earlier)


def held_rows(connection):
    """How many session schedules ``backward`` could not restore as workflow schedules and would remove."""
    count = 0
    for action_text, legacy_text in connection.execute(f"SELECT action_ref_json, legacy_ref FROM {SCHEDULES} WHERE action_kind='session'"):
        legacy = json.loads(legacy_text) if legacy_text else {}
        if legacy.get('agent_id') is None or not json.loads(action_text).get('workflow'):
            count += 1
    return count
