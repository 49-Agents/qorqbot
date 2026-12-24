"""What the owner's dashboard reads of sessions: ``GET /api/root/sessions`` (read-only, private, no-store) and the guard that
keeps a session's conversation read-only (``POST`` on its chat routes answers 403 ``session_read_only``)."""

from qorqut_operations.contracts import DomainError

from . import store

VIEW_STATES = ('active', 'all')


def row_view(row, last):
    """One session as the list shows it."""
    decoded = store.decoded(row)
    return {'id': decoded['id'], 'title': decoded['title'], 'type': decoded['type'], 'state': decoded['state'],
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
        return {'sessions': [row_view(row, store.last_update(uow.connection, row['id'])) for row in rows]}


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
