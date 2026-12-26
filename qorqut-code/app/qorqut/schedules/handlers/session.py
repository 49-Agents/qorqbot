from datetime import timedelta

from qorqut_operations.contracts import DomainError

from qorqut.schedules.handlers import report_paused, run_result, utc_now
from qorqut.schedules.timing import first_slot_with_grace
from qorqut.sessions import store
from qorqut.workflow_runs import inbox

FIRST_SLOT_GRACE = timedelta(hours=1)


class SessionScheduleHandler:
    on_exhausted = 'end'
    on_invalid = staticmethod(report_paused)

    def __init__(self, runtime=None, *, clock=None):
        self.runtime = runtime
        self._clock = clock or utc_now

    @property
    def sessions(self):
        service = getattr(self.runtime, 'sessions', None)
        if service is None:
            raise DomainError('operation_unavailable', 'Sessions are not available')
        return service

    def validate(self, ref, ctx, uow):
        """Database only: this runs inside the engine's write unit."""
        self.sessions.check_scheduled(uow, ref)

    def first_slot(self, schedule, now):
        return first_slot_with_grace(schedule['when_json'], now, FIRST_SLOT_GRACE)

    def busy(self, schedule, uow):
        row = uow.connection.execute(
            "SELECT id, title, state FROM sessions WHERE schedule_id=? AND state NOT IN ('ended','crashed') LIMIT 1",
            (schedule['id'],)).fetchone()
        if row is None:
            return False
        if row['state'] == 'waiting' and uow.connection.execute(
                'SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? AND event_type=? LIMIT 1',
                (inbox.SOURCE_TYPE, row['id'], inbox.SCHEDULE_BLOCKED)).fetchone() is None:
            inbox.tell_coordinator(
                uow, inbox.SCHEDULE_BLOCKED, row['id'],
                f'The schedule {schedule["id"]} ({schedule["name"]}) skips its runs: its previous session '
                f'"{row["title"]}" ({row["id"]}) is still waiting. Answer it or stop it with sessions_stop.')
        return True

    def claim(self, schedule, slot, uow):
        return {'session_id': self.sessions.start_scheduled(uow, schedule)}, 'claimed'

    def describe(self, ref):
        what = f"workflow {ref['workflow']}" if ref.get('workflow') else f"\"{ref.get('title', 'session')}\""
        return f"Session {what} ({ref.get('type') or 'general'})"

    def result(self, produced_ref, uow):
        session_id = (produced_ref or {}).get('session_id')
        row = store.get(uow.connection, session_id) if session_id else None
        if row is None:
            return None
        state = row['state']
        last = store.last_update(uow.connection, session_id)
        if state == 'ended':
            status = 'done' if row['end_reason'] == 'done' else 'failed'
        else:
            status = 'failed' if state == 'crashed' else 'pending'
        return run_result(status, state, (last or {}).get('text') or state)
