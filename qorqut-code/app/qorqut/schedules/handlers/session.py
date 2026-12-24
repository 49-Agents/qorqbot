"""Session action handler for the unified scheduling engine: a run of the schedule is a session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from qorqut_operations.contracts import DomainError

from qorqut.schedules.timing import FirstSlotDecision, first_slot_with_grace
from qorqut.sessions import store
from qorqut.workflow_runs import inbox

FIRST_SLOT_GRACE = timedelta(hours=1)


class SessionScheduleHandler:
    """Handles ``action_kind = 'session'`` schedules inside the engine's write unit.

    The action is a saved ``sessions_start``. Creating or changing the schedule needed the owner's card, so a run starts with
    no Signoff: ``claim`` makes the queued session, which the sessions pass opens when there is room."""

    on_exhausted = 'end'

    def __init__(self, runtime=None, *, clock=None):
        self.runtime = runtime
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def sessions(self):
        service = getattr(self.runtime, 'sessions', None)
        if service is None:
            raise DomainError('operation_unavailable', 'Sessions are not available')
        return service

    def validate(self, ref: dict, ctx, uow) -> None:
        """The saved start still makes sense, judged from the database alone: the engine calls this inside its one write unit,
        so no file is read here. Whether the type, the workflow and the toolkits still exist is settled when the sessions pass
        opens the session; if they do not, the session ends refused and the schedule is paused with the reason."""
        self.sessions.check_scheduled(uow, ref)

    def first_slot(self, schedule: dict, now: datetime) -> FirstSlotDecision:
        """Apply the 1-hour first-slot grace rule."""
        return first_slot_with_grace(schedule['when_json'], now, FIRST_SLOT_GRACE)

    def busy(self, schedule: dict, uow) -> bool:
        """True while a session of this schedule has not ended. A session that is only ``waiting`` (its turn ended without a
        report, so it waits for Ordubashy) holds the schedule too: Ordubashy is told once per such session."""
        row = uow.connection.execute(
            "SELECT id, title, state FROM sessions WHERE schedule_id=? AND state NOT IN ('ended','crashed') LIMIT 1",
            (schedule['id'],)).fetchone()
        if row is None:
            return False
        if row['state'] == 'waiting' and uow.connection.execute(
                'SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? AND event_type=? LIMIT 1',
                (inbox.SOURCE_TYPE, row['id'], inbox.SCHEDULE_BLOCKED)).fetchone() is None:
            inbox.tell_coordinator(uow, inbox.SCHEDULE_BLOCKED, row['id'],
                                   f'The schedule {schedule["id"]} ({schedule["name"]}) skips its runs: its previous session '
                                   f'"{row["title"]}" ({row["id"]}) is still waiting. Answer it or stop it with sessions_stop.')
        return True

    def claim(self, schedule: dict, slot: datetime, uow) -> tuple[dict, str]:
        """Insert a queued session (and the run of its workflow) for the saved start: database rows only."""
        return {'session_id': self.sessions.start_scheduled(uow, schedule)}, 'claimed'

    def describe(self, ref: dict) -> str:
        what = f"workflow {ref['workflow']}" if ref.get('workflow') else f"\"{ref.get('title', 'session')}\""
        return f"Session {what} ({ref.get('type') or 'general'})"

    def result(self, produced_ref: dict, uow) -> dict | None:
        """The session's final update."""
        session_id = (produced_ref or {}).get('session_id')
        row = store.get(uow.connection, session_id) if session_id else None
        if row is None:
            return None
        state = row['state']
        last = store.last_update(uow.connection, session_id)
        status = ('done' if row['end_reason'] == 'done' else 'failed') if state in ('ended', 'crashed') else 'pending'
        if state == 'crashed':
            status = 'failed'
        summary = (last or {}).get('text') or state
        return {'status': status, 'state': state, 'summary': summary, 'cost': None}

    def on_invalid(self, schedule: dict, reason: str, uow) -> None:
        """Tell Ordubashy when an active session schedule is auto-paused."""
        inbox.tell_coordinator(uow, inbox.SCHEDULE_PAUSED, schedule['id'],
                               f'The schedule {schedule["id"]} ({schedule["name"]}) was paused: {reason}')
