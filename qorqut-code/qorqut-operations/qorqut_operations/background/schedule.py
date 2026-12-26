from datetime import datetime, timedelta, timezone
import functools
import re
from zoneinfo import ZoneInfo

_BOUNDS = (0, 59), (0, 23), (1, 31), (1, 12), (0, 7)  # minute, hour, day of month, month, day of week (0 and 7 are Sunday)


class RoutineError(ValueError):
    pass


def stamp(instant=None):
    return (instant or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def instant(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if moment.tzinfo is None:
        raise RoutineError("timestamp must include a timezone")
    return moment.astimezone(timezone.utc)


def _parse_field(field, low, high):
    values = set()
    for term in field.split(","):
        match = re.fullmatch(r"(?:\*|(\d+)(?:-(\d+))?)(?:/(\d+))?", term)
        if not match:
            raise RoutineError(f"invalid cron field: {field}")
        first, last, step = (part and int(part) for part in match.groups())
        if step is not None and first is not None and last is None:
            raise RoutineError("steps require * or a range")
        if first is None:
            first, last = low, high
        elif last is None:
            last = first
        if step == 0 or not low <= first <= last <= high:
            raise RoutineError(f"cron field out of range: {field}")
        values.update(range(first, last + 1, step or 1))
    return frozenset(value % 7 for value in values) if high == 7 else frozenset(values)


@functools.lru_cache(maxsize=256)
def parse_cron(when):
    """The allowed values of each field, and which fields start with ``*``."""
    fields = when.split() if isinstance(when, str) else ()
    if len(fields) != 5:
        raise RoutineError("when must be a five-field cron expression")
    return (tuple(_parse_field(field, *bounds) for field, bounds in zip(fields, _BOUNDS)),
            tuple(field.startswith("*") for field in fields))


def zone(tz):
    if not isinstance(tz, str):
        return tz
    try:
        return ZoneInfo(tz)
    except (KeyError, ValueError) as exc:
        raise RoutineError(f"invalid timezone: {tz}") from exc


def _slot(when, at, tz, step):
    ((minutes, hours, days, months, weekdays), wild), tz = parse_cron(when), zone(tz)
    current = instant(at).replace(second=0, microsecond=0) + max(step, timedelta())
    # Eight years hold a February 29 even around 2100. Steps in UTC never meet a local time that a clock change skips, and meet
    # a repeated one twice, which the caller's record of finished slots sorts out.
    for _ in range(8 * 366 * 24 * 60):
        local = current.astimezone(tz)
        if local.minute in minutes and local.hour in hours and local.month in months:
            day, weekday = local.day in days, local.isoweekday() % 7 in weekdays
            if day and weekday if wild[2] or wild[4] else day or weekday:
                return current
        current += step
    raise RoutineError("cron has no matching slot within eight years")


def next_slot(when, after, tz):
    """The first slot after the minute of ``after``."""
    return _slot(when, after, tz, timedelta(minutes=1))


def prev_slot(when, before, tz):
    """The last slot up to and including the minute of ``before``."""
    return _slot(when, before, tz, timedelta(minutes=-1))
