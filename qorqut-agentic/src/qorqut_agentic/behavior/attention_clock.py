"""Pure reminder-clock arithmetic for the shared Todo boards.

``advance`` reduces one agent's stored board clock and at most one genuine event to the next stored mapping
and delivery advice. It is stdlib-only so the runtime can call it under any lock and tests can advance synthetic
time without sleeping.

Stored mapping (timestamps are UTC ISO-8601 strings or ``None``):

- ``board_mode``: the board mode already accounted for (``empty``/``normal``/``reassess``).
- ``board_due_at``: the next board occurrence, or ``None`` while there is no unfinished work or an unchanged
  board reminder has already been delivered.
- ``last_agent_activity_at``/``last_owner_message_at``: monotonic event watermarks.
- ``focus_generation``: retained as part of the reminder occurrence key; this reducer only carries it through.
- ``reminder_sequence``: delivered occurrences already acknowledged.

The temporary ``delivered_kind`` input key names the occurrence that was delivered and is never returned.
Every delivered receipt advances ``reminder_sequence`` once. ``due_at`` is the occurrence deadline and the
eligibility flags compare it with ``now``; a future deadline is still reported so the runtime can schedule it.

Timing rules:

- ``normal``: entry and mode switches arm ``max(now + 3m, last_owner + 15m)``. Genuine agent activity extends
  the deadline to ``max(D, activity + 3m)``; an owner message extends it to ``max(D, message + 15m)``.
- ``reassess``: entry and mode switches arm ``max(now + 30m, last_owner + 15m)``; activity does not move it,
  and an owner message still extends it to ``max(D, message + 15m)``.
- ``empty`` arms nothing, so Done/Cancelled work cannot keep a reminder running.
- A delivered board reminder does not rearm the clock. The runtime's unchanged-board key suppresses another
  reminder until the counted Task IDs or statuses change.

Older duplicate activity is inert. The reducer only advises delivery: it never changes a Task or starts a model turn.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

__all__ = ('advance',)

BOARD_MODES = ('empty', 'normal', 'reassess')
EVENTS = (None, 'agent_activity', 'owner_message', 'delivered')
BOARD_INTERVAL = {'normal': timedelta(minutes=3), 'reassess': timedelta(minutes=30)}
BOARD_KIND = {'normal': 'board_normal', 'reassess': 'board_reassess'}
BOARD_KINDS = frozenset(BOARD_KIND.values())
OWNER_MESSAGE_BUFFER = timedelta(minutes=15)
_STORED_TIMESTAMPS = ('board_due_at', 'last_agent_activity_at', 'last_owner_message_at')


def _instant(value, field):
    """Parse a stored or caller-supplied UTC moment; ``None`` stays ``None``."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            raise ValueError(f'{field} must be an ISO-8601 UTC timestamp') from None
    if not isinstance(value, datetime):
        raise ValueError(f'{field} must be a datetime or an ISO-8601 UTC timestamp')
    if value.tzinfo is None:
        raise ValueError(f'{field} must be timezone-aware')
    return value.astimezone(timezone.utc)


def _stamp(value):
    """Return the repository's canonical UTC ISO form, or ``None``."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _count(value, field):
    """Return a non-negative integer counter, defaulting an absent value to zero."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{field} must be a non-negative integer')
    return value


def _previous(state):
    """Normalize the stored mapping without keeping a reference to caller values."""
    if not isinstance(state, Mapping):
        raise TypeError('state must be a mapping of the stored clock fields')
    mode = state.get('board_mode')
    if mode is not None and mode not in BOARD_MODES:
        raise ValueError(f'state board_mode must be one of {BOARD_MODES}')
    previous = {'board_mode': mode,
        'focus_generation': _count(state.get('focus_generation'), 'state focus_generation'),
        'reminder_sequence': _count(state.get('reminder_sequence'), 'state reminder_sequence')}
    previous.update({name: _instant(state.get(name), name) for name in _STORED_TIMESTAMPS})
    return previous


def _arm(mode, moment, owner_at):
    """Arm a board occurrence from a moment, preserving the owner-message buffer."""
    due = moment + BOARD_INTERVAL[mode]
    if owner_at is not None:
        due = max(due, owner_at + OWNER_MESSAGE_BUFFER)
    return due


def advance(state, *, now, mode, focus_generation, event=None, event_at=None, backoff=None):
    """Return the next stored board clock mapping plus delivery advice."""
    if mode not in BOARD_MODES:
        raise ValueError(f'mode must be one of {BOARD_MODES}')
    if event not in EVENTS:
        raise ValueError(f'event must be one of {EVENTS}')
    current = _instant(now, 'now')
    if current is None:
        raise ValueError('now is required')
    moment = current if event_at is None else _instant(event_at, 'event_at')
    previous = _previous(state)
    generation = _count(focus_generation, 'focus_generation')
    delivered = None
    if event == 'delivered':
        delivered = state.get('delivered_kind')
        if delivered not in BOARD_KINDS:
            raise ValueError('delivered requires state delivered_kind to name a board occurrence')

    agent_at = previous['last_agent_activity_at']
    owner_at = previous['last_owner_message_at']
    activity = event == 'agent_activity' and (agent_at is None or moment > agent_at)
    message = event == 'owner_message' and (owner_at is None or moment > owner_at)
    if activity:
        agent_at = moment
    if message:
        owner_at = moment
    sequence = previous['reminder_sequence'] + (1 if event == 'delivered' else 0)
    fresh = None
    if backoff is not None:
        if not isinstance(backoff, Mapping):
            raise TypeError('backoff must be a mapping')
        earlier = _instant(backoff.get('previous_delivery_at'), 'previous_delivery_at')
        changed = _instant(backoff.get('changed_at'), 'changed_at')
        if changed is not None and (earlier is None or changed > earlier):
            fresh = changed

    board_due = None
    if mode != 'empty':
        if delivered in BOARD_KINDS:
            board_due = None
        elif previous['board_mode'] != mode or previous['board_due_at'] is None:
            board_due = _arm(mode, current, owner_at)
        else:
            board_due = previous['board_due_at']
            if activity and mode == 'normal':
                board_due = max(board_due, moment + BOARD_INTERVAL['normal'])
            if message:
                board_due = max(board_due, moment + OWNER_MESSAGE_BUFFER)
            if fresh is not None:
                board_due = min(board_due, _arm(mode, fresh, owner_at))

    kind, due_at = BOARD_KIND.get(mode), board_due
    chat_not_before = board_due
    return {'board_mode': mode,
        'board_due_at': _stamp(board_due),
        'last_agent_activity_at': _stamp(agent_at),
        'last_owner_message_at': _stamp(owner_at),
        'focus_generation': generation,
        'reminder_sequence': sequence,
        'kind': kind,
        'due_at': _stamp(due_at),
        'hook_eligible': due_at is not None and current >= due_at,
        'chat_not_before': _stamp(chat_not_before),
        'chat_eligible': chat_not_before is not None and current >= chat_not_before}
