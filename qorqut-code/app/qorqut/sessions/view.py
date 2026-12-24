"""What a session looks like at the moment somebody asks, for its manager's tools and the owner's dashboard
(``GET /api/root/sessions``: read-only, private, no-store), and the guard that keeps a session's conversation read-only
(``POST`` on its chat routes answers 403 ``session_read_only``).

The stored ``state`` says what the pass does with a session; what is shown is one word for where it stands now:

``queued``, ``starting``    it has not opened yet
``running``                 it works: a turn, also one the program started, or its own background commands and helpers after a
                            turn that ended without a report
``question``, ``blocked``   it reported that and waits for its manager
``turn_ended``              its turn ended without a report
``failed``                  its turn ended in an error (``reason``)
``cut``                     its process was stopped in the middle of its work, and nothing goes on by itself
``cannot_continue``         its conversation takes no further message (``reason``)
``done``                    it reported done; it ends with that turn
``ended``, ``crashed``      it was stopped, or its process died

Between turns the word is that of the last update, so what a session is shown as and what its manager was told never differ.
"""

from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import account_errors, state as host_state

from . import store

VIEW_STATES = ('active', 'all')
REASON_LIMIT = 300


def replacing(runtime, agent_id) -> bool:
    """Whether the program itself is closing this session's process to open it again (a restart, or a fresh conversation for
    one that is full): it goes on by itself."""
    compaction = getattr(runtime, 'compaction', None)
    return runtime.native_chat.opener.busy(agent_id) or compaction is not None and compaction.under_way(agent_id)


def look(runtime, row) -> dict | None:
    """What the process of an open session shows now, with ``working`` and ``last_activity_at``; None when it cannot be told."""
    if row['state'] not in ('running', 'waiting'):
        return None
    try:
        host = runtime.native_chat.opener.managed.snapshot(row['id'])
        # A turn the program started shows only as activity.
        working = host.get('phase') in ('working', 'blocked') or host.get('phase') == 'idle' and bool(host.get('activity'))
        at = host.get('last_activity_at')
        if at is None:
            at = (host_state.read_host(host_state.agent_state(runtime.paths, row['id'])) or {}).get('last_activity_at')
        return {**host, 'working': working or replacing(runtime, row['id']), 'last_activity_at': at}
    except Exception:  # noqa: BLE001 - the stored record is still shown
        return None


def state_of(row, last, host) -> str:
    if row['end_reason'] == 'done':
        return 'done'
    if row['state'] not in ('running', 'waiting'):
        return row['state']
    if host is not None and host['working']:
        return 'running'
    turn_ended = 'running' if host is not None and host.get('background') else 'turn_ended'
    if row['state'] == 'running':
        ended = host is not None and (host.get('turn_finished_at') or '') > (row['turn_seen_at'] or '')
        if not ended or host.get('turn_error_kind') == account_errors.CONTEXT_FULL:
            return 'running'                    # its message is on the way, or the pass is about to settle how it ended
        return store.FAILED if host.get('last_turn_status') == 'error' else turn_ended
    if last is None or last['kind'] == 'reply':
        return turn_ended
    if last['kind'] == store.CANNOT_CONTINUE and not store.cannot_continue(row, last):
        return store.FAILED                     # it has another model now
    return last['kind']


def row_view(row, last, host=None):
    """One session as the list shows it."""
    decoded = store.decoded(row)
    state = state_of(row, last, host)
    reason = last['text'][:REASON_LIMIT] if last is not None and last['kind'] in (*store.BAD_ENDS, 'crashed') else None
    return {'id': decoded['id'], 'title': decoded['title'], 'type': decoded['type'], 'state': state,
            'reason': reason if state in (*store.BAD_ENDS, 'crashed') else None,
            'last_activity_at': None if host is None else host['last_activity_at'],
            'manager_id': decoded['manager_id'], 'task_ids': decoded['task_ids_json'], 'client': decoded['client'],
            'model': decoded['model'], 'created_at': decoded['created_at'], 'started_at': decoded['started_at'],
            'ended_at': decoded['ended_at'], 'end_reason': decoded['end_reason'],
            'last_update': None if last is None else {'kind': last['kind'], 'created_at': last['created_at']}}


def sessions_view(runtime, state='all') -> dict:
    if state not in VIEW_STATES:
        raise DomainError('validation_error', 'state is active or all')
    with runtime.database.read() as uow:
        rows = store.listing(uow.connection, states=store.OPEN_STATES if state == 'active' else None)
        # Not ended first, then the ended ones: each newest first (the listing is newest first already).
        rows = [row for row in rows if row['state'] in store.OPEN_STATES] + [row for row in rows if row['state'] not in store.OPEN_STATES]
        return {'sessions': [row_view(row, store.last_update(uow.connection, row['id']), look(runtime, row)) for row in rows]}


def is_session(connection, agent_id) -> bool:
    try:
        return connection.execute('SELECT 1 FROM sessions WHERE id=?', (agent_id,)).fetchone() is not None
    except Exception:  # noqa: BLE001 - a store before the upgrade has no sessions
        return False


def require_not_session(database, agent_id) -> None:
    with database.read() as uow:
        connection = getattr(uow, 'connection', None)       # a stub store without one has no sessions
        if connection is not None and is_session(connection, agent_id):
            raise DomainError('session_read_only', 'A session is read-only here: only its manager talks to it')
