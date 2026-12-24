"""Reads and writes of the durable session rows and their updates.

``get`` is the seam other parts code against: ``qorqut.sessions.store.get(connection, session_id) -> dict | None`` returns
the plan's columns of one session. Everything else here takes the connection of a read unit or of a writable unit and
changes nothing but ``sessions`` and ``session_updates``."""

import json

STATES = ('queued', 'starting', 'running', 'waiting', 'ended', 'crashed')
LIVE_STATES = ('starting', 'running', 'waiting')
OPEN_STATES = ('queued', *LIVE_STATES)
UPDATE_KINDS = ('done', 'question', 'blocked', 'reply', 'crashed')
ASKED = ('question', 'blocked')
# A turn that ended without a report is a ``reply`` row. When it did not end well, ``output_json`` holds which of these it was
# (``turn``) and the model it ran on; every read below gives that word as the update's ``kind``.
FAILED, CUT, CANNOT_CONTINUE = 'failed', 'cut', 'cannot_continue'
BAD_ENDS = (FAILED, CUT, CANNOT_CONTINUE)
JSON_COLUMNS = {'task_ids_json': list, 'arguments_json': dict, 'toolkits_json': list}


def _dict(cursor, row):
    return dict(zip((column[0] for column in cursor.description), row))


def _update(cursor, row):
    found = _dict(cursor, row)
    if found['kind'] == 'reply' and found['output_json']:
        ended = json.loads(found['output_json'])
        found.update(kind=ended['turn'], model=ended['model'], output_json=None)
    return found


def get(connection, session_id):
    """Return the plan's columns for one session, or None when it does not exist."""
    cursor = connection.execute('SELECT * FROM sessions WHERE id=?', (session_id,))
    row = cursor.fetchone()
    return _dict(cursor, row) if row is not None else None


def decoded(row):
    """The row with its JSON columns decoded (lists and objects)."""
    if row is None:
        return None
    return {key: (json.loads(value) if key in JSON_COLUMNS and isinstance(value, str) else value) for key, value in row.items()}


def listing(connection, *, states=None, manager_id=None):
    where, params = [], []
    if states:
        where.append('state IN (' + ','.join('?' for _ in states) + ')')
        params += list(states)
    if manager_id:
        where.append('manager_id=?')
        params.append(manager_id)
    cursor = connection.execute('SELECT * FROM sessions' + (' WHERE ' + ' AND '.join(where) if where else '')
                                + ' ORDER BY created_at DESC, id DESC', params)
    return [_dict(cursor, row) for row in cursor.fetchall()]


def count_live(connection) -> int:
    return connection.execute("SELECT count(*) FROM sessions WHERE state IN ('starting','running','waiting')").fetchone()[0]


def queued(connection, limit):
    # A session that is one run of a workflow waits until the engine run exists (the workflow runs' outside pass starts it).
    cursor = connection.execute("SELECT * FROM sessions WHERE state='queued' AND (workflow_ref IS NULL OR EXISTS "
                                "(SELECT 1 FROM workflow_runs r WHERE r.id=sessions.id AND r.engine_run_id IS NOT NULL)) "
                                "ORDER BY created_at, id LIMIT ?", (limit,))
    return [_dict(cursor, row) for row in cursor.fetchall()]


def live(connection):
    cursor = connection.execute("SELECT * FROM sessions WHERE state IN ('starting','running','waiting') ORDER BY created_at, id")
    return [_dict(cursor, row) for row in cursor.fetchall()]


def change(connection, session_id, **values) -> None:
    """Set columns of one session row."""
    if not values:
        return
    connection.execute('UPDATE sessions SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE id=?',
                       (*values.values(), session_id))


def change_if(connection, session_id, states, *, same=None, **values) -> bool:
    """Compare-and-set: set columns only while the row is still in one of ``states`` (and, in ``same``, still holds those column
    values). True when the row matched, so a stop or a report that came first is never undone."""
    where, params = ['id=?', 'state IN (' + ','.join('?' for _ in states) + ')'], [session_id, *states]
    for key, value in (same or {}).items():
        where.append(f'{key} IS ?')
        params.append(value)
    cursor = connection.execute('UPDATE sessions SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE ' + ' AND '.join(where),
                                (*values.values(), *params))
    return cursor.rowcount == 1


def ended_active(connection, limit=20):
    """Ended or crashed sessions whose agent is still active: the ones the pass has left to retire."""
    cursor = connection.execute(
        "SELECT s.* FROM sessions s JOIN agent_profiles a ON a.agent_id=s.id WHERE s.state IN ('ended','crashed') "
        "AND a.status='active' ORDER BY s.ended_at, s.id LIMIT ?", (limit,))
    return [_dict(cursor, row) for row in cursor.fetchall()]


def has_acknowledged(connection) -> bool:
    return connection.execute(
        'SELECT 1 FROM session_updates u WHERE u.read_at IS NULL AND u.event_id IS NOT NULL AND EXISTS ('
        'SELECT 1 FROM inbox_deliveries d WHERE d.event_id=u.event_id AND d.acknowledged_at IS NOT NULL) LIMIT 1').fetchone() is not None


def add_update(connection, *, update_id, session_id, kind, text, output=None, event_id=None, at):
    if kind in BAD_ENDS:
        kind, output = 'reply', {'turn': kind, 'model': get(connection, session_id)['model']}
    connection.execute('INSERT INTO session_updates(id,session_id,kind,text,output_json,event_id,created_at) VALUES(?,?,?,?,?,?,?)',
                       (update_id, session_id, kind, text, None if output is None else json.dumps(output, sort_keys=True),
                        event_id, at))


def update_view(row):
    """One update as a tool or the dashboard shows it."""
    if row is None:
        return None
    return {'id': row['id'], 'session_id': row['session_id'], 'kind': row['kind'], 'text': row['text'],
            'output': json.loads(row['output_json']) if row['output_json'] else None, 'created_at': row['created_at'],
            'read_at': row['read_at']}


def updates_of(connection, session_id, *, limit=50):
    cursor = connection.execute('SELECT * FROM session_updates WHERE session_id=? ORDER BY created_at DESC, id DESC LIMIT ?',
                                (session_id, limit))
    return [_update(cursor, row) for row in cursor.fetchall()]


def update(connection, update_id):
    cursor = connection.execute('SELECT * FROM session_updates WHERE id=?', (update_id,))
    row = cursor.fetchone()
    return _update(cursor, row) if row is not None else None


def last_update(connection, session_id):
    cursor = connection.execute('SELECT * FROM session_updates WHERE session_id=? ORDER BY created_at DESC, id DESC LIMIT 1',
                                (session_id,))
    row = cursor.fetchone()
    return _update(cursor, row) if row is not None else None


def cannot_continue(row, last) -> bool:
    """Whether the last turn of ``row`` showed that its conversation can take no further message on the model it still has."""
    return last is not None and last['kind'] == CANNOT_CONTINUE and last['model'] == row['model']


def settle_acknowledged(connection, at) -> int:
    """An update whose inbox event Ordubashy acknowledged is read: the two views of one row settle each other."""
    return connection.execute(
        'UPDATE session_updates SET read_at=? WHERE read_at IS NULL AND event_id IS NOT NULL AND EXISTS ('
        'SELECT 1 FROM inbox_deliveries d WHERE d.event_id=session_updates.event_id AND d.acknowledged_at IS NOT NULL)', (at,)).rowcount


def unread(connection, *, manager_id, session_id=None):
    """The oldest unread update of a manager's sessions."""
    cursor = connection.execute(
        'SELECT u.* FROM session_updates u JOIN sessions s ON s.id=u.session_id WHERE u.read_at IS NULL AND s.manager_id=? '
        'AND NOT EXISTS (SELECT 1 FROM inbox_deliveries d WHERE d.event_id=u.event_id AND d.acknowledged_at IS NOT NULL) '
        + ('AND u.session_id=? ' if session_id else '') + 'ORDER BY u.created_at, u.id LIMIT 1',
        (manager_id, session_id) if session_id else (manager_id,))
    row = cursor.fetchone()
    return _update(cursor, row) if row is not None else None


def mark_read(connection, update, at) -> None:
    connection.execute('UPDATE session_updates SET read_at=? WHERE id=? AND read_at IS NULL', (at, update['id']))
    if update['event_id'] is not None:
        connection.execute('UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE event_id=? AND acknowledged_at IS NULL',
                           (at, 'read with sessions_wait', update['event_id']))
