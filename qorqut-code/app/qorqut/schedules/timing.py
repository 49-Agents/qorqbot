from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from qorqut_operations.background.schedule import RoutineError, instant, next_slot, prev_slot, zone

UNIT_SECONDS = {'minutes': 60, 'hours': 3600, 'days': 86400}
MAX_SKIPPED_COUNT = 10000


@dataclass(frozen=True)
class FirstSlotDecision:
    """``end`` means the schedule never fires again."""
    fire_slot: datetime | None
    next_at: datetime | None
    last_slot: datetime | None
    invalid_detail: str | None = None
    end: bool = False


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def parse_instant(value: str | datetime) -> datetime:
    try:
        return instant(value)
    except ValueError as exc:
        raise RoutineError(f'invalid timestamp: {value}') from exc


def wall_slot_for(slot, tz_name):
    return slot.astimezone(zone(tz_name)).strftime('%Y-%m-%dT%H:%M') if tz_name else None


def interval_period(when):
    every, unit = when.get('every'), when.get('unit')
    if type(every) is not int or every < 1 or unit not in UNIT_SECONDS:
        raise RoutineError('interval requires integer every >= 1 and unit in minutes, hours or days')
    return timedelta(seconds=every * UNIT_SECONDS[unit])


def _non_fold(find, cron, moment, tz_name, back=timedelta(0)):
    tz = zone(tz_name)
    slot = find(cron, moment, tz)
    while slot.astimezone(tz).fold:
        slot = find(cron, slot - back, tz)
    return slot


def prev_non_fold_slot(cron, before, tz_name):
    """At or before ``before``."""
    return _non_fold(prev_slot, cron, before, tz_name, timedelta(minutes=1))


def next_non_fold_slot(cron: str, after: datetime, tz_name: str) -> datetime:
    """Strictly after ``after``."""
    return _non_fold(next_slot, cron, after, tz_name)


def _cron(when):
    cron, tz_name = when['cron'], when['timezone']
    if not tz_name:
        raise RoutineError('cron schedule requires timezone')
    return cron, tz_name


def _check_zone(when):
    if when.get('timezone'):
        zone(when['timezone'])


def first_slot_with_grace(when: dict, now: datetime, grace: timedelta) -> FirstSlotDecision:
    kind = when.get('kind')
    if kind == 'cron':
        cron, tz_name = _cron(when)
        slot = prev_non_fold_slot(cron, now, tz_name)
        following = next_non_fold_slot(cron, now, tz_name)
    elif kind == 'interval':
        period = interval_period(when)
        _check_zone(when)
        if when.get('at') is None:
            return FirstSlotDecision(now, now + period, now)
        anchor = parse_instant(when['at'])
        if anchor > now:
            return FirstSlotDecision(None, anchor, None)
        slot = anchor + (now - anchor) // period * period
        following = slot + period
    elif kind == 'once':
        _check_zone(when)
        at = parse_instant(when['at'])
        if at > now:
            return FirstSlotDecision(None, at, None)
        if now - at <= grace:
            return FirstSlotDecision(at, None, at, end=True)
        return FirstSlotDecision(None, None, None, invalid_detail='time has passed', end=True)
    else:
        raise RoutineError(f'unknown schedule kind: {kind!r}')
    return FirstSlotDecision(slot if now - slot <= grace else None, following, slot)


def next_due_slot(when, last_slot, stored_next_at, now):
    """``(due_slot, skipped_count, following, should_end)``; ``due_slot`` None: not due."""
    kind = when.get('kind')
    if kind == 'cron':
        cron, tz_name = _cron(when)
        due = prev_non_fold_slot(cron, now, tz_name)
        if last_slot is None:
            cursor = parse_instant(stored_next_at)
        else:
            last = parse_instant(last_slot)
            if due <= last:
                return None, 0, next_non_fold_slot(cron, now, tz_name), False
            cursor = next_non_fold_slot(cron, last, tz_name)
        skipped = 0
        while cursor < due and skipped < MAX_SKIPPED_COUNT:
            skipped += 1
            cursor = next_non_fold_slot(cron, cursor, tz_name)
        return due, skipped, next_non_fold_slot(cron, now, tz_name), False
    if kind == 'interval':
        period = interval_period(when)
        _check_zone(when)
        if last_slot is not None:
            anchor = parse_instant(last_slot)
            steps = (now - anchor) // period
            if steps < 1:
                return None, 0, anchor + period, False
            due, skipped = anchor + steps * period, steps - 1
        else:
            anchor = parse_instant(when['at'] if when.get('at') is not None else stored_next_at)
            if now < anchor:
                return None, 0, anchor, False
            due = anchor + (now - anchor) // period * period
            skipped = max(0, (due - max(anchor, parse_instant(stored_next_at))) // period)
        return due, skipped, due + period, False
    if kind == 'once':
        _check_zone(when)
        at = parse_instant(when['at'])
        if now < at:
            return None, 0, at, False
        done = last_slot is not None and parse_instant(last_slot) >= at
        return None if done else at, 0, None, True
    raise RoutineError(f'unknown schedule kind: {kind!r}')
