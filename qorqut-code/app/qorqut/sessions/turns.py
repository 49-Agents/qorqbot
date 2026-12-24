"""How the last turn of a session went whose process is gone: read from the event log that process leaves behind
(``managed_runtime/host.py``; the next process of the session starts a new one)."""

from qorqut.managed_runtime import state as host_state

ALL = 1_000_000                                         # the log is bounded by the process that writes it
BY_CLOSE = ('process_exited', 'session_closed')         # a turn that ended only because its process did


def left(paths, agent_id) -> tuple[str | None, dict | None]:
    """``(when the work that was cut off was last seen to begin or go on, or None, the last turn that ended by itself, or
    None)``. Background commands and helpers that still ran are cut off too, unless the session was only asked to close after
    its turn: then the turn's end counts."""
    began = finished = at = None
    closing, background = False, 0
    for event in host_state.read_events_file(host_state.agent_state(paths, agent_id), limit=ALL):
        kind = event.get('type')
        if not closing:
            at = event.get('ts')
            background = event.get('count') if kind == 'background_tasks' else background
        if kind == 'turn_started' or kind == 'activity' and not (event.get('helper') and background):
            began = began or event.get('ts')            # a turn the program started shows only as activity
        elif kind == 'host_state' and event.get('state') == 'closing':
            closing = True
            background = 0 if event.get('reason') == 'after_turn' else background
        elif kind == 'turn_finished':
            if event.get('reason') in BY_CLOSE or closing and event.get('status') == 'interrupted':
                began = began or event.get('ts')
            else:
                began, finished = None, event
    return began or (at if background else None), finished
