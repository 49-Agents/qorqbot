"""Words a session is shown with: queued, starting, running, question, blocked, turn_ended, failed, cut, cannot_continue, done, ended, crashed.
Between turns it is that of the last update, so what is shown and what the manager was told never differ."""
from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import account_errors, state as host_state
from qorqut.watcher.view import watcher_view

from . import store

VIEW_STATES = ('active', 'all')
REASON_LIMIT = 300


def replacing(runtime, agent_id) -> bool:
    compaction = getattr(runtime, 'compaction', None)
    return runtime.native_chat.opener.busy(agent_id) or compaction is not None and compaction.under_way(agent_id)


def look(runtime, row) -> dict | None:
    """What the process of an open session shows now, plus ``working`` and ``last_activity_at``; None when it cannot be told."""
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
    except Exception:       # the stored record is still shown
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
    data = store.decoded(row)
    state = state_of(row, last, host)
    troubled = (*store.BAD_ENDS, 'crashed')
    explained = state in troubled and last is not None and last['kind'] in troubled
    return {**{name: data[name] for name in ('id', 'title', 'type')}, 'state': state,
            'reason': last['text'][:REASON_LIMIT] if explained else None,
            'last_activity_at': None if host is None else host['last_activity_at'],
            'manager_id': data['manager_id'], 'task_ids': data['task_ids_json'],
            **{name: data[name] for name in ('client', 'model', 'created_at', 'started_at', 'ended_at', 'end_reason')},
            'last_update': None if last is None else {'kind': last['kind'], 'created_at': last['created_at']}}


def sessions_view(runtime, state='all') -> dict:
    if state not in VIEW_STATES:
        raise DomainError('validation_error', 'state is active or all')
    with runtime.database.read() as uow:
        rows = store.listing(uow.connection, states=store.OPEN_STATES if state == 'active' else None)
        rows.sort(key=lambda row: row['state'] not in store.OPEN_STATES)      # stable: each group stays newest first
        return {'sessions': [row_view(row, store.last_update(uow.connection, row['id']), look(runtime, row)) for row in rows],
                'watcher': watcher_view(runtime, uow.connection)}


def is_session(connection, agent_id) -> bool:
    try:
        return connection.execute('SELECT 1 FROM sessions WHERE id=?', (agent_id,)).fetchone() is not None
    except Exception:       # a store before the upgrade has no sessions
        return False


def require_not_session(database, agent_id) -> None:
    with database.read() as uow:
        connection = getattr(uow, 'connection', None)       # a stub store without one has no sessions
        if connection is not None and is_session(connection, agent_id):
            raise DomainError('session_read_only', 'A session is read-only here: only its manager talks to it')
