"""Shared timing calculations for unified schedules (cron with DST fold skip, interval, once)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from qorqut_operations.background.schedule import RoutineError, instant, next_slot, prev_slot, zone

UNIT_SECONDS = {'minutes': 60, 'hours': 3600, 'days': 86400}
MAX_SKIPPED_COUNT = 10000


@dataclass(frozen=True)
class FirstSlotDecision:
    """Outcome of evaluating ``first_slot(schedule, now)`` when ``next_at`` is NULL."""

    fire_slot: datetime | None
    next_at: datetime | None
    last_slot: datetime | None
    invalid_detail: str | None = None
    end: bool = False


def stamp(value: datetime) -> str:
    """Format an aware datetime as canonical microsecond UTC ISO-8601 with trailing Z."""
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def parse_instant(value: str | datetime) -> datetime:
    """Parse an aware ISO timestamp into UTC, raising ``RoutineError`` when malformed or naive."""
    try:
        return instant(value)
    except ValueError as exc:
        raise RoutineError(f'invalid timestamp: {value}') from exc


def wall_slot_for(slot: datetime, tz_name: str | None) -> str | None:
    """Local wall-clock minute ``YYYY-MM-DDTHH:MM`` in ``tz_name``, or None when no zone is given."""
    if not tz_name:
        return None
    return slot.astimezone(zone(tz_name)).strftime('%Y-%m-%dT%H:%M')


def interval_period(when: dict) -> timedelta:
    """Validate and convert an interval ``when_json`` payload into a ``timedelta``."""
    every = when.get('every')
    unit = when.get('unit')
    if type(every) is not int or every < 1 or unit not in UNIT_SECONDS:
        raise RoutineError('interval requires integer every >= 1 and unit in minutes, hours or days')
    return timedelta(seconds=every * UNIT_SECONDS[unit])


def prev_non_fold_slot(cron: str, before: datetime, tz_name: str) -> datetime:
    """Latest cron slot at or before ``before`` in ``tz_name``, skipping repeated DST fold=1 minutes."""
    tz = zone(tz_name)
    slot = prev_slot(cron, before, tz)
    while slot.astimezone(tz).fold:
        slot = prev_slot(cron, slot - timedelta(minutes=1), tz)
    return slot


def next_non_fold_slot(cron: str, after: datetime, tz_name: str) -> datetime:
    """Next cron slot strictly after ``after`` in ``tz_name``, skipping repeated DST fold=1 minutes."""
    tz = zone(tz_name)
    slot = next_slot(cron, after, tz)
    while slot.astimezone(tz).fold:
        slot = next_slot(cron, slot, tz)
    return slot


def first_slot_with_grace(when: dict, now: datetime, grace: timedelta) -> FirstSlotDecision:
    """Evaluate a newly created/changed schedule according to a grace window for immediate catch-up."""
    kind = when.get('kind')
    if kind == 'cron':
        cron, tz_name = when['cron'], when['timezone']
        if not tz_name:
            raise RoutineError('cron schedule requires timezone')
        slot = prev_non_fold_slot(cron, now, tz_name)
        following = next_non_fold_slot(cron, now, tz_name)
        if now - slot <= grace:
            return FirstSlotDecision(fire_slot=slot, next_at=following, last_slot=slot)
        return FirstSlotDecision(fire_slot=None, next_at=following, last_slot=slot)
    if kind == 'interval':
        period = interval_period(when)
        if when.get('timezone'):
            zone(when['timezone'])
        anchor_raw = when.get('at')
        if anchor_raw is None:
            return FirstSlotDecision(fire_slot=now, next_at=now + period, last_slot=now)
        anchor = parse_instant(anchor_raw)
        if anchor > now:
            return FirstSlotDecision(fire_slot=None, next_at=anchor, last_slot=None)
        steps = int((now - anchor) // period)
        slot = anchor + steps * period
        following = slot + period
        if now - slot <= grace:
            return FirstSlotDecision(fire_slot=slot, next_at=following, last_slot=slot)
        return FirstSlotDecision(fire_slot=None, next_at=following, last_slot=slot)
    if kind == 'once':
        if when.get('timezone'):
            zone(when['timezone'])
        at = parse_instant(when['at'])
        if at > now:
            return FirstSlotDecision(fire_slot=None, next_at=at, last_slot=None)
        if now - at <= grace:
            return FirstSlotDecision(fire_slot=at, next_at=None, last_slot=at, end=True)
        return FirstSlotDecision(fire_slot=None, next_at=None, last_slot=None,
                                 invalid_detail='time has passed', end=True)
    raise RoutineError(f'unknown schedule kind: {kind!r}')


def next_due_slot(when: dict, last_slot: str | None, stored_next_at: str, now: datetime):
    """Return ``(due_slot, skipped_count, following_dt, should_end)`` or ``None`` if not yet due."""
    kind = when.get('kind')
    if kind == 'cron':
        cron, tz_name = when['cron'], when['timezone']
        if not tz_name:
            raise RoutineError('cron schedule requires timezone')
        due_slot = prev_non_fold_slot(cron, now, tz_name)
        if last_slot is not None:
            last_dt = parse_instant(last_slot)
            if due_slot <= last_dt:
                return None, 0, next_non_fold_slot(cron, now, tz_name), False
            cursor = next_non_fold_slot(cron, last_dt, tz_name)
        else:
            cursor = parse_instant(stored_next_at)
        skipped = 0
        while cursor < due_slot and skipped < MAX_SKIPPED_COUNT:
            skipped += 1
            cursor = next_non_fold_slot(cron, cursor, tz_name)
        return due_slot, skipped, next_non_fold_slot(cron, now, tz_name), False
    if kind == 'interval':
        period = interval_period(when)
        if when.get('timezone'):
            zone(when['timezone'])
        if last_slot is not None:
            anchor = parse_instant(last_slot)
            steps = int((now - anchor) // period)
            if steps < 1:
                return None, 0, anchor + period, False
            due_slot = anchor + steps * period
            skipped = steps - 1
        else:
            anchor = parse_instant(when['at'] if when.get('at') is not None else stored_next_at)
            if now < anchor:
                return None, 0, anchor, False
            steps = int((now - anchor) // period)
            due_slot = anchor + steps * period
            first_due = max(anchor, parse_instant(stored_next_at))
            skipped = max(0, int((due_slot - first_due) // period))
        return due_slot, skipped, due_slot + period, False
    if kind == 'once':
        if when.get('timezone'):
            zone(when['timezone'])
        at = parse_instant(when['at'])
        if now < at:
            return None, 0, at, False
        if last_slot is not None and parse_instant(last_slot) >= at:
            return None, 0, None, True
        return at, 0, None, True
    raise RoutineError(f'unknown schedule kind: {kind!r}')
