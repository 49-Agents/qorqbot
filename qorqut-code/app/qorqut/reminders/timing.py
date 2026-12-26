from datetime import datetime, timezone
import functools

from qorqut_operations.background.schedule import RoutineError, next_slot, parse_cron, zone
from qorqut_operations.contracts import DomainError

UTC = timezone.utc


def stamp(value):
    """The stored form: fixed-width UTC with microseconds, so text order is time order."""
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def parse_at(value, label="Reminder time"):
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.utcoffset() is not None:
            return when.astimezone(UTC)
    except (ValueError, OverflowError, AttributeError):
        pass
    raise DomainError("validation_error", f"{label} must include a timezone offset")


def _invalid(error):
    return DomainError("validation_error", f"Invalid recurrence: {error}")


def normalize_recurrence(recurrence):
    try:
        schedule = " ".join(recurrence["schedule"].split())
        name = recurrence["timezone"]
        parse_cron(schedule)
        zone(name)
    except (RoutineError, KeyError, TypeError, AttributeError) as error:
        raise _invalid(error) from None
    return schedule, name


# The slot search walks minute by minute, so one answer per calendar and minute is kept.
@functools.lru_cache(maxsize=128)
def _slot_after(schedule, name, minute):
    tz = zone(name)
    slot = next_slot(schedule, minute, tz)
    while slot.astimezone(tz).fold:
        slot = next_slot(schedule, slot, tz)
    return slot.astimezone(UTC)


def first_slot_after(schedule, name, after):
    """The first slot strictly after ``after``, skipping a repeated (DST fold) wall time."""
    try:
        return _slot_after(schedule, name, after.astimezone(UTC).replace(second=0, microsecond=0))
    except RoutineError as error:
        raise _invalid(error) from None
