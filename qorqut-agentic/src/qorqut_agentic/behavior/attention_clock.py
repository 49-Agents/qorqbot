"""When an agent is next reminded of its board. Pure arithmetic, so it may run under any lock."""
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

__all__ = ("advance",)

_MODES = ("empty", "normal", "reassess")
_EVENTS = (None, "agent_activity", "owner_message", "delivered")
_INTERVAL = {"normal": timedelta(minutes=3), "reassess": timedelta(minutes=30)}
_OWNER_PAUSE = timedelta(minutes=15)


def _instant(value, field):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"{field} must be an ISO-8601 UTC timestamp") from None
    if not isinstance(value, datetime):
        raise ValueError(f"{field} must be a datetime or an ISO-8601 UTC timestamp")
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return value and value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _count(value, field):
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def advance(state, *, now, mode, focus_generation, event=None, event_at=None, backoff=None):
    """The clock to store after one event, and whether a reminder is due.

    ``state`` is what an earlier call returned; for the event ``delivered`` it also names the reminder in
    ``delivered_kind``. A delivered reminder does not start the clock again."""
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}")
    if event not in _EVENTS:
        raise ValueError(f"event must be one of {_EVENTS}")
    current = _instant(now, "now")
    if current is None:
        raise ValueError("now is required")
    moment = current if event_at is None else _instant(event_at, "event_at")
    if not isinstance(state, Mapping):
        raise TypeError("state must be a mapping of the stored clock fields")
    before = state.get("board_mode")
    if before is not None and before not in _MODES:
        raise ValueError(f"state board_mode must be one of {_MODES}")
    _count(state.get("focus_generation"), "state focus_generation")
    sequence = _count(state.get("reminder_sequence"), "state reminder_sequence")
    due, agent_at, owner_at = (_instant(state.get(name), name) for name in (
        "board_due_at", "last_agent_activity_at", "last_owner_message_at"))
    generation = _count(focus_generation, "focus_generation")
    delivered = event == "delivered"
    if delivered and state.get("delivered_kind") not in ("board_normal", "board_reassess"):
        raise ValueError("delivered requires state delivered_kind to name a board occurrence")

    # An event that is not newer than the last one of its kind counts for nothing.
    activity = event == "agent_activity" and (agent_at is None or moment > agent_at)
    message = event == "owner_message" and (owner_at is None or moment > owner_at)
    agent_at = moment if activity else agent_at
    owner_at = moment if message else owner_at
    changed = None
    if backoff is not None:
        if not isinstance(backoff, Mapping):
            raise TypeError("backoff must be a mapping")
        previous = _instant(backoff.get("previous_delivery_at"), "previous_delivery_at")
        changed = _instant(backoff.get("changed_at"), "changed_at")
        if changed is not None and previous is not None and changed <= previous:
            changed = None

    def armed(start):
        due = start + _INTERVAL[mode]
        return due if owner_at is None else max(due, owner_at + _OWNER_PAUSE)

    if mode == "empty" or delivered:
        due = None
    elif before != mode or due is None:
        due = armed(current)
    else:
        if activity and mode == "normal":
            due = max(due, moment + _INTERVAL[mode])
        if message:
            due = max(due, moment + _OWNER_PAUSE)
        if changed is not None:
            due = min(due, armed(changed))
    eligible = due is not None and current >= due
    return {"board_mode": mode, "board_due_at": _stamp(due), "last_agent_activity_at": _stamp(agent_at),
            "last_owner_message_at": _stamp(owner_at), "focus_generation": generation,
            "reminder_sequence": sequence + delivered, "kind": None if mode == "empty" else "board_" + mode,
            "due_at": _stamp(due), "hook_eligible": eligible, "chat_not_before": _stamp(due), "chat_eligible": eligible}
