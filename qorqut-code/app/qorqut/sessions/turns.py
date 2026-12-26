"""How the last turn went of a session whose process is gone, from the event log that process left behind."""
from qorqut.managed_runtime import state as host_state

LOG_LIMIT = 1_000_000                                   # the log is bounded by the process that writes it
BY_CLOSE = ('process_exited', 'session_closed')         # a turn that ended only because its process did


def left(paths, agent_id) -> tuple[str | None, dict | None]:
    """``(when cut-off work was last seen to begin or go on, the last turn that ended by itself)``, at most one of
    them set by the turns. Background work that still ran counts as cut, unless the close was only asked for after
    the turn."""
    cut_since = last_turn = latest = None
    closing, running_behind = False, 0
    events = host_state.read_events_file(host_state.agent_state(paths, agent_id), limit=LOG_LIMIT)
    for event in events:
        name, at = event.get('type'), event.get('ts')
        if not closing:
            latest = at
            if name == 'background_tasks':
                running_behind = event.get('count')
        # A turn the program started shows only as activity; a helper's activity beside background work is not one.
        if name == 'turn_started' or name == 'activity' and not (event.get('helper') and running_behind):
            cut_since = cut_since or at
        elif name == 'host_state' and event.get('state') == 'closing':
            closing = True
            if event.get('reason') == 'after_turn':
                running_behind = 0
        elif name == 'turn_finished':
            if event.get('reason') in BY_CLOSE or closing and event.get('status') == 'interrupted':
                cut_since = cut_since or at
            else:
                cut_since, last_turn = None, event
    return cut_since or (latest if running_behind else None), last_turn
