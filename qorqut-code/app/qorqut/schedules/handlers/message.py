from collections import Counter
import json

from qorqut_operations.background.schedule import RoutineError, parse_cron, zone
from qorqut_operations.inbox.broadcasts import _stamp
from qorqut_operations.inbox.dispatch import insert_pending_deliveries

from qorqut.reminders import firing as reminder_firing
from qorqut.schedules.handlers import run_result, utc_now
from qorqut.schedules.timing import FirstSlotDecision, interval_period, next_non_fold_slot, parse_instant


def _is_reminder(ref):
    return bool(ref) and 'reminder_id' in ref


def _reminder_result(occurrence_id, uow):
    row = uow.connection.execute(
        'SELECT published_at, close_reason FROM reminder_occurrences WHERE id=?', (occurrence_id,)).fetchone()
    if row is None:
        return None
    if row['published_at'] is not None:
        return run_result('done', 'delivered', 'Reminder delivered')
    if row['close_reason'] is not None:
        return run_result('failed', row['close_reason'], f"Reminder {row['close_reason']} before delivery")
    return run_result('pending', 'pending', 'Reminder waiting for delivery')


class MessageScheduleHandler:
    on_exhausted = 'pause'
    keeps_cursor_on_pause = True

    def __init__(self, *, clock=None):
        self._clock = clock or utc_now

    def validate(self, ref, ctx, uow):
        """The dispatcher rechecks authority at delivery time."""

    def first_slot(self, schedule, now):
        when = schedule['when_json']
        kind = when.get('kind')
        if kind == 'cron':
            tz_name = when['timezone']
            if not tz_name:
                raise RoutineError('cron schedule requires timezone')
            parse_cron(when['cron'])
            zone(tz_name)
            next_at = next_non_fold_slot(when['cron'], now, tz_name)
        elif kind in ('interval', 'once'):
            period = interval_period(when) if kind == 'interval' else None
            if when.get('timezone'):
                zone(when['timezone'])
            if kind == 'once':
                next_at = parse_instant(when['at'])
            else:
                next_at = now + period if when.get('at') is None else parse_instant(when['at'])
        else:
            raise RoutineError(f'unknown schedule kind: {kind!r}')
        return FirstSlotDecision(None, next_at, None)

    def reported_slot(self, schedule, due_slot):
        """Broadcasts report the oldest due time; a snoozed reminder its own time, a missed one the latest slot."""
        stored = due_slot if schedule.get('next_at') is None else parse_instant(schedule['next_at'])
        return max(stored, due_slot) if _is_reminder(schedule.get('action_ref_json')) else stored

    def busy(self, schedule, uow):
        return False

    def claim(self, schedule, slot, uow):
        action = schedule.get('action_ref_json') or {}
        if _is_reminder(action):
            return reminder_firing.claim(uow.connection, action['reminder_id'], slot, self._clock())
        broadcast_id = action.get('broadcast_id') or schedule['id']
        row = uow.connection.execute(
            'SELECT id, project_id, sender_id, delivery, message, recipients_json FROM broadcasts WHERE id=?',
            (broadcast_id,)).fetchone()
        if row is None:
            raise RuntimeError(f'Missing broadcast payload {broadcast_id}')
        recipients = [
            recipient for recipient in json.loads(row['recipients_json'])
            if not uow.connection.execute(
                "SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json, '$.role.id')='session'",
                (recipient['agent_id'],)).fetchone()]
        if not recipients:
            return {'broadcast_id': broadcast_id,
                    'reason': 'no recipients remain; sessions never receive a scheduled message'}, 'skipped_invalid'
        occurrence = insert_pending_deliveries(
            uow.connection, broadcast_id=broadcast_id, sender_id=row['sender_id'], delivery='inbox',
            message=row['message'], project_id=row['project_id'], recipients=recipients, trigger='schedule',
            scheduled_at=_stamp(slot), created_at=_stamp(self._clock()))
        return {'broadcast_id': broadcast_id, 'occurrence': occurrence}, 'claimed'

    @staticmethod
    def after_commit(produced, runtime):
        if any(isinstance(ref, dict) and 'occurrence_id' in ref and 'reminder_id' in ref for ref in produced):
            nudges = getattr(runtime, 'inbox_nudges', None)
            if nudges is not None:
                nudges.wake()

    def describe(self, ref):
        if _is_reminder(ref):
            return f"Reminder {ref['reminder_id']}"
        return f"Message broadcast {(ref or {}).get('broadcast_id') or ''}".strip()

    def result(self, produced_ref, uow):
        if not produced_ref:
            return None
        if 'occurrence_id' in produced_ref:
            return _reminder_result(produced_ref['occurrence_id'], uow)
        broadcast_id, occurrence = produced_ref.get('broadcast_id'), produced_ref.get('occurrence')
        if not broadcast_id or occurrence is None:
            return None
        counts = Counter(row['state'] for row in uow.connection.execute(
            'SELECT state FROM broadcast_deliveries WHERE broadcast_id=? AND occurrence=?',
            (broadcast_id, occurrence)).fetchall())
        if not counts:
            return None
        if 'pending' in counts:
            status, state = 'pending', 'pending'
        elif set(counts) == {'delivered'}:
            status, state = 'done', 'delivered'
        else:
            status, state = 'failed', next(iter(counts)) if len(counts) == 1 else 'mixed'
        detail = ', '.join(f'{count} {name}' for name, count in sorted(counts.items()))
        return run_result(status, state, f'Occurrence {occurrence}: {detail}')
