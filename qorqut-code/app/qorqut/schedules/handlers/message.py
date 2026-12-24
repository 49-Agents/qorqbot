"""Message action handler for the unified scheduling engine: broadcasts and reminders.

The payload store is told by the key in ``action_ref_json``: ``broadcast_id`` (``broadcasts``) or ``reminder_id`` (``reminders``)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json

from qorqut_operations.background.schedule import RoutineError, parse_cron, zone
from qorqut_operations.inbox.broadcasts import _stamp
from qorqut_operations.inbox.dispatch import insert_pending_deliveries

from qorqut.reminders import firing as reminder_firing
from qorqut.schedules.timing import (
    FirstSlotDecision,
    interval_period,
    next_non_fold_slot,
    parse_instant,
)


class MessageScheduleHandler:
    """Handles ``action_kind = 'message'`` schedules inside the engine's write unit."""

    on_exhausted = 'pause'
    keeps_cursor_on_pause = True

    def __init__(self, *, clock=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def validate(self, ref: dict, ctx, uow) -> None:
        """Delivery-time recheck in the dispatcher remains the authority gate."""

    def first_slot(self, schedule: dict, now: datetime) -> FirstSlotDecision:
        """Compute the initial ``next_at`` without firing immediately, as the removed broadcast tools did."""
        when = schedule['when_json']
        kind = when.get('kind')
        if kind == 'cron':
            tz_name = when['timezone']
            if not tz_name:
                raise RoutineError('cron schedule requires timezone')
            parse_cron(when['cron'])
            zone(tz_name)
            return FirstSlotDecision(
                fire_slot=None,
                next_at=next_non_fold_slot(when['cron'], now, tz_name),
                last_slot=None,
            )
        if kind == 'interval':
            period = interval_period(when)
            if when.get('timezone'):
                zone(when['timezone'])
            anchor_raw = when.get('at')
            next_at = parse_instant(anchor_raw) if anchor_raw is not None else now + period
            return FirstSlotDecision(fire_slot=None, next_at=next_at, last_slot=None)
        if kind == 'once':
            if when.get('timezone'):
                zone(when['timezone'])
            return FirstSlotDecision(fire_slot=None, next_at=parse_instant(when['at']), last_slot=None)
        raise RoutineError(f'unknown schedule kind: {kind!r}')

    @staticmethod
    def _is_reminder(ref) -> bool:
        return bool(ref) and 'reminder_id' in ref

    def reported_slot(self, schedule: dict, due_slot: datetime) -> datetime:
        """Broadcasts report the earliest outstanding due time (stored ``next_at``). A reminder reports the latest of
        its stored time and the latest slot, as the reminder pass did: a snooze fires at its own time, a missed slot after
        downtime once, with the latest slot."""
        if self._is_reminder(schedule.get('action_ref_json')):
            stored = parse_instant(schedule['next_at']) if schedule.get('next_at') is not None else due_slot
            return max(stored, due_slot)
        if schedule.get('next_at') is not None:
            return parse_instant(schedule['next_at'])
        return due_slot

    def busy(self, schedule: dict, uow) -> bool:
        """Broadcasts have no overlap lock."""
        return False

    def claim(self, schedule: dict, slot: datetime, uow) -> tuple[dict, str]:
        """Insert pending ``broadcast_deliveries`` rows (broadcast), or make the one reminder occurrence (reminder)."""
        action = schedule.get('action_ref_json') or {}
        if self._is_reminder(action):
            return reminder_firing.claim(uow.connection, action['reminder_id'], slot, self._clock())
        broadcast_id = action.get('broadcast_id') or schedule['id']
        row = uow.connection.execute(
            'SELECT id, project_id, sender_id, delivery, message, recipients_json '
            'FROM broadcasts WHERE id=?',
            (broadcast_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f'Missing broadcast payload {broadcast_id}')
        recipients = [recipient for recipient in json.loads(row['recipients_json'])
                      if not uow.connection.execute(
                          "SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json, '$.role.id')='session'",
                          (recipient['agent_id'],)).fetchone()]
        if not recipients:
            # Nothing left to deliver to (for example every recipient is now a session): the engine records the
            # firing as skipped and does not count it.
            return {'broadcast_id': broadcast_id, 'reason': 'no recipients remain; sessions never receive a scheduled message'}, 'skipped_invalid'
        occurrence = insert_pending_deliveries(
            uow.connection,
            broadcast_id=broadcast_id,
            sender_id=row['sender_id'],
            delivery='inbox',
            message=row['message'],
            project_id=row['project_id'],
            recipients=recipients,
            trigger='schedule',
            scheduled_at=_stamp(slot),
            created_at=_stamp(self._clock()),
        )
        return {'broadcast_id': broadcast_id, 'occurrence': occurrence}, 'claimed'

    @staticmethod
    def after_commit(produced: list, runtime) -> None:
        """A claimed reminder occurrence is published by the reminder pass, which runs inside the nudge backend's loop: wake that
        loop at once so an alert reaches the owner now, not up to a pass interval later. Runs after the engine's write unit."""
        if any(isinstance(ref, dict) and 'occurrence_id' in ref and 'reminder_id' in ref for ref in produced):
            nudges = getattr(runtime, 'inbox_nudges', None)
            if nudges is not None:
                nudges.wake()

    def describe(self, ref: dict) -> str:
        if self._is_reminder(ref):
            return f"Reminder {ref['reminder_id']}"
        broadcast_id = (ref or {}).get('broadcast_id') or ''
        return f'Message broadcast {broadcast_id}'.strip()

    def result(self, produced_ref: dict, uow) -> dict | None:
        """Aggregate delivery outcomes for ``produced_ref`` from ``broadcast_deliveries``."""
        if not produced_ref:
            return None
        if 'occurrence_id' in produced_ref:
            return self._reminder_result(produced_ref, uow)
        broadcast_id = produced_ref.get('broadcast_id')
        occurrence = produced_ref.get('occurrence')
        if not broadcast_id or occurrence is None:
            return None
        rows = uow.connection.execute(
            'SELECT state FROM broadcast_deliveries WHERE broadcast_id=? AND occurrence=?',
            (broadcast_id, occurrence),
        ).fetchall()
        if not rows:
            return None
        counts = Counter(row['state'] for row in rows)
        states = set(counts)
        if 'pending' in states:
            status, state = 'pending', 'pending'
        elif states == {'delivered'}:
            status, state = 'done', 'delivered'
        else:
            status = 'failed'
            state = next(iter(states)) if len(states) == 1 else 'mixed'
        detail = ', '.join(f'{count} {name}' for name, count in sorted(counts.items()))
        return {'status': status, 'state': state, 'summary': f'Occurrence {occurrence}: {detail}', 'cost': None}

    @staticmethod
    def _reminder_result(produced_ref: dict, uow) -> dict | None:
        row = uow.connection.execute(
            'SELECT published_at, close_reason FROM reminder_occurrences WHERE id=?', (produced_ref['occurrence_id'],)).fetchone()
        if row is None:
            return None
        if row['published_at'] is not None:
            return {'status': 'done', 'state': 'delivered', 'summary': 'Reminder delivered', 'cost': None}
        if row['close_reason'] is not None:
            return {'status': 'failed', 'state': row['close_reason'], 'summary': f"Reminder {row['close_reason']} before delivery",
                    'cost': None}
        return {'status': 'pending', 'state': 'pending', 'summary': 'Reminder waiting for delivery', 'cost': None}


__all__ = ['MessageScheduleHandler']
