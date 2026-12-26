"""The Watcher on the owner's screen: the fixed row beside the sessions (``GET /api/root/sessions``, key ``watcher``), and
the guard that keeps its conversation read-only (``POST`` on its chat routes answers 403 ``session_read_only``)."""
from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError

from qorqut import account_state
from qorqut.agents.global_scope import active_role_holders
from qorqut.agents.roles import WATCHER_ROLE, is_watcher
from qorqut.managed_runtime import mode
from qorqut.native_chat.opener import OFF_STATES

from .schema import RUNS

TITLE = 'Watcher'


def watcher_view(runtime, connection) -> dict | None:
    """The row as it is now, or None while no agent holds the role. It only reads.

    ``state`` is one word: ``running`` a run is under way; ``off`` none will start (the schedule is switched off, the agent
    is turned off, or agents run in terminals); ``queued`` a run waits to start; ``no_client`` it waits and neither Claude
    Code nor Codex is ready; else ``waiting`` for the next one."""
    holders = active_role_holders(connection, WATCHER_ROLE)
    # A store without the table of runs has no Watcher to show.
    if not holders or connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                         (RUNS,)).fetchone() is None:
        return None
    agent_id, runs = holders[0], runtime.watcher.runs
    found = connection.execute('SELECT desired_state FROM native_session_owners WHERE agent_id=?', (agent_id,)).fetchone()
    desired = found['desired_state'] if found else None       # an agent that never bound a session is on
    open_runs = {row['state'] for row in connection.execute(f"SELECT state FROM {RUNS} WHERE state IN ('queued','running')")}
    if 'running' in open_runs:
        state = 'running'
    elif runs.schedule() is None or desired in OFF_STATES or mode.is_terminal(runtime.paths):
        state = 'off'
    else:
        state = 'queued' if 'queued' in open_runs else 'waiting'
    if state == 'queued' and _no_client():
        state = 'no_client'
    last = connection.execute(f"SELECT state,finished_at,result_json FROM {RUNS} WHERE state IN ('done','abandoned') "
                              'ORDER BY finished_at DESC LIMIT 1').fetchone()
    return {'id': agent_id, 'title': TITLE, 'state': state, 'can_turn_on': desired == 'stopped',
            'next_run_at': runs.next_run_at() if state == 'waiting' else None,
            'last_run': last and {'state': last['state'], 'finished_at': last['finished_at'],
                                  'items': json.loads(last['result_json'] or '{}').get('item_count', 0)}}


def _no_client() -> bool:
    """Whether the recently read client status says neither is ready; a status that cannot be read says nothing."""
    view = account_state.clients_view()
    return bool(view) and not any(isinstance(row, dict) and row.get('installed') and row.get('signed_in')
                                  for row in view.values())


def require_watcher_writable(database, agent_id) -> None:
    """Refuses a write into the Watcher's conversation: only its scheduled watch writes there."""
    with database.read() as uow:
        connection = getattr(uow, 'connection', None)       # a stub store without one has no Watcher
        if connection is not None and is_watcher(connection, agent_id):
            raise DomainError('session_read_only', 'The Watcher is read-only here: it only runs its scheduled watch')
