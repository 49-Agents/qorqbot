"""Session rows and updates; callers pass the connection of a read or writable unit."""
import json

STATES = ('queued', 'starting', 'running', 'waiting', 'ended', 'crashed')
LIVE_STATES = ('starting', 'running', 'waiting')
OPEN_STATES = ('queued', *LIVE_STATES)
ASKED = ('question', 'blocked')
# A turn that ended without a report is stored as a `reply` whose output_json names one of these and the model it ran on;
# every read below gives that word as the update's `kind`.
BAD_ENDS = (FAILED, CUT, CANNOT_CONTINUE) = ('failed', 'cut', 'cannot_continue')
JSON_COLUMNS = {'task_ids_json': list, 'arguments_json': dict, 'toolkits_json': list}

_IN_LIVE = "state IN ('starting','running','waiting')"
_ACKNOWLEDGED = 'EXISTS (SELECT 1 FROM inbox_deliveries d WHERE d.event_id={}.event_id AND d.acknowledged_at IS NOT NULL)'


def rows(connection, sql, params=()) -> list[dict]:
    cursor = connection.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def first(connection, sql, params=()):
    return next(iter(rows(connection, sql, params)), None)


def _updates(connection, sql, params):
    found = rows(connection, sql, params)
    for row in found:
        if row['kind'] == 'reply' and row['output_json']:
            ended = json.loads(row['output_json'])
            row.update(kind=ended['turn'], model=ended['model'], output_json=None)
    return found


def _places(values):
    return ','.join('?' for _ in values)


def get(connection, session_id):
    return first(connection, 'SELECT * FROM sessions WHERE id=?', (session_id,))


def decoded(row):
    if row is None:
        return None
    return {key: (json.loads(value) if key in JSON_COLUMNS and isinstance(value, str) else value) for key, value in row.items()}


def listing(connection, *, states=None, manager_id=None):
    where, params = [], []
    if states:
        where.append(f'state IN ({_places(states)})')
        params += list(states)
    if manager_id:
        where.append('manager_id=?')
        params.append(manager_id)
    return rows(connection, 'SELECT * FROM sessions' + (' WHERE ' + ' AND '.join(where) if where else '')
                + ' ORDER BY created_at DESC, id DESC', params)


def count_live(connection) -> int:
    return connection.execute(f'SELECT count(*) FROM sessions WHERE {_IN_LIVE}').fetchone()[0]


def queued(connection, limit):
    # A session that is a workflow run waits until the engine run exists.
    return rows(connection, "SELECT * FROM sessions WHERE state='queued' AND (workflow_ref IS NULL OR EXISTS "
                "(SELECT 1 FROM workflow_runs r WHERE r.id=sessions.id AND r.engine_run_id IS NOT NULL)) "
                "ORDER BY created_at, id LIMIT ?", (limit,))


def live(connection):
    return rows(connection, f'SELECT * FROM sessions WHERE {_IN_LIVE} ORDER BY created_at, id')


def _set(values):
    return 'UPDATE sessions SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE '


def change(connection, session_id, **values) -> None:
    if values:
        connection.execute(_set(values) + 'id=?', (*values.values(), session_id))


def change_if(connection, session_id, states, *, same=None, **values) -> bool:
    """Compare-and-set, so that a stop or report that came first is never undone."""
    same = same or {}
    where = ['id=?', f'state IN ({_places(states)})', *(f'{key} IS ?' for key in same)]
    cursor = connection.execute(_set(values) + ' AND '.join(where), (*values.values(), session_id, *states, *same.values()))
    return cursor.rowcount == 1


def ended_active(connection, limit=20):
    return rows(connection, "SELECT s.* FROM sessions s JOIN agent_profiles a ON a.agent_id=s.id "
                "WHERE s.state IN ('ended','crashed') AND a.status='active' ORDER BY s.ended_at, s.id LIMIT ?", (limit,))


def has_acknowledged(connection) -> bool:
    return connection.execute('SELECT 1 FROM session_updates u WHERE u.read_at IS NULL AND u.event_id IS NOT NULL AND '
                              + _ACKNOWLEDGED.format('u') + ' LIMIT 1').fetchone() is not None


def add_update(connection, *, update_id, session_id, kind, text, output=None, event_id=None, at):
    if kind in BAD_ENDS:
        kind, output = 'reply', {'turn': kind, 'model': get(connection, session_id)['model']}
    connection.execute('INSERT INTO session_updates(id,session_id,kind,text,output_json,event_id,created_at) VALUES(?,?,?,?,?,?,?)',
                       (update_id, session_id, kind, text, None if output is None else json.dumps(output, sort_keys=True),
                        event_id, at))


def update_events(connection, events) -> list[int]:
    """Those of the inbox ``events`` that announce a session update: ``deliver`` writes the message and the update under one
    id and links the update to the message's event."""
    return [row[0] for row in connection.execute(
        "SELECT e.id FROM inbox_events e JOIN session_updates u ON u.id=e.source_id AND u.event_id=e.id "
        "WHERE e.source_type='agent_messages' AND e.id IN (SELECT value FROM json_each(?))", (json.dumps(list(events)),))]


def update_view(row):
    if row is None:
        return None
    view = {name: row[name] for name in ('id', 'session_id', 'kind', 'text')}
    view['output'] = json.loads(row['output_json']) if row['output_json'] else None
    return {**view, 'created_at': row['created_at'], 'read_at': row['read_at']}


def updates_of(connection, session_id, *, limit=50):
    return _updates(connection, 'SELECT * FROM session_updates WHERE session_id=? ORDER BY created_at DESC, id DESC LIMIT ?',
                    (session_id, limit))


def update(connection, update_id):
    return next(iter(_updates(connection, 'SELECT * FROM session_updates WHERE id=?', (update_id,))), None)


def last_update(connection, session_id):
    return next(iter(_updates(connection, 'SELECT * FROM session_updates WHERE session_id=? ORDER BY created_at DESC, id DESC LIMIT 1',
                              (session_id,))), None)


def cannot_continue(row, last) -> bool:
    return last is not None and last['kind'] == CANNOT_CONTINUE and last['model'] == row['model']


def settle_acknowledged(connection, at) -> int:
    return connection.execute('UPDATE session_updates SET read_at=? WHERE read_at IS NULL AND event_id IS NOT NULL AND '
                              + _ACKNOWLEDGED.format('session_updates'), (at,)).rowcount


def unread(connection, *, manager_id, session_id=None):
    return _updates(connection,
                    'SELECT u.*,s.title FROM session_updates u JOIN sessions s ON s.id=u.session_id WHERE u.read_at IS NULL '
                    'AND s.manager_id=? AND NOT ' + _ACKNOWLEDGED.format('u') + ' '
                    + ('AND u.session_id=? ' if session_id else '') + 'ORDER BY u.created_at, u.id',
                    (manager_id, session_id) if session_id else (manager_id,))


def mark_read(connection, update, at) -> None:
    connection.execute('UPDATE session_updates SET read_at=? WHERE id=? AND read_at IS NULL', (at, update['id']))
    if update['event_id'] is not None:
        connection.execute('UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE event_id=? AND acknowledged_at IS NULL',
                           (at, 'read with sessions_wait', update['event_id']))


def direct_message(connection, message_id, sender, recipient, body, at, visibility=None) -> int:
    """An agent's direct message as ``agents_message_send`` writes one, so the inbox nudge delivers it; returns the
    event id."""
    column, mark, extra = ('visibility_json,', '?,', (visibility,)) if visibility is not None else ('', '', ())
    event_id = connection.execute(
        'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,' + column + 'created_at) '
        "VALUES(NULL,'agent_messages',?,?,'direct_message',?," + mark + '?)',
        (message_id, sender, body[:160], *extra, at)).lastrowid
    connection.execute(
        'INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,'
        'current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)',
        (message_id, event_id, sender, recipient, message_id, body, at, sender, recipient))
    connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (recipient, event_id))
    return event_id
