from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import logging
from threading import Event, Thread

from qorqut_operations.background.schedule import RoutineError
from qorqut_operations.contracts import DomainError, canonical_bytes, new_id
from qorqut_operations.storage.repositories import decode_row

from qorqut.native_chat.nudges import isolated
from qorqut.reminders.service import savepoint
from qorqut.schedules.handlers import HandlerRegistry, default_handlers
from qorqut.schedules.schema import FIRINGS, SCHEDULES
from qorqut.schedules.timing import next_due_slot, parse_instant, stamp, wall_slot_for

LOG = logging.getLogger(__name__)
ENGINE_OPERATION = 'schedule_engine.pass'
_DUE = f"FROM {SCHEDULES} WHERE status='active' AND (next_at IS NULL OR next_at <= ?) ORDER BY created_at, id"


def _text(moment):
    return None if moment is None else stamp(moment)


def _exhausted(policy, reason):
    if policy == 'pause':
        return 'paused', 'finished'
    if policy == 'end':
        return 'ended', reason
    raise ValueError(f'Unsupported on_exhausted policy: {policy!r}')


def _reported(handler, schedule, due):
    return handler.reported_slot(schedule, due) if hasattr(handler, 'reported_slot') else due


def _already_waiting(uow, identity, slot_text):
    last = uow.connection.execute(
        f'SELECT slot, claim_outcome FROM {FIRINGS} WHERE schedule_id=? ORDER BY fired_at DESC, rowid DESC LIMIT 1',
        (identity,)).fetchone()
    return last is not None and (last[0], last[1]) == (slot_text, 'skipped_overlap')


def _record(uow, schedule, slot, wall_slot, fired_at, outcome, skipped=0, produced=None, detail=None):
    ref_json = None if produced is None else canonical_bytes(produced).decode('utf-8')
    uow.connection.execute(
        f'INSERT INTO {FIRINGS}(id,schedule_id,schedule_revision,slot,wall_slot,fired_at,claim_outcome,'
        'skipped_count,produced_ref_json,detail) VALUES(?,?,?,?,?,?,?,?,?,?)',
        (new_id(), schedule['id'], schedule['revision'], slot, wall_slot, fired_at, outcome, skipped, ref_json, detail))


def _exhaust(uow, identity, policy):
    status, reason = _exhausted(policy, None)
    uow.connection.execute(
        f'UPDATE {SCHEDULES} SET status=?, paused_reason=coalesce(?, paused_reason), next_at=NULL WHERE id=?',
        (status, reason, identity))


def _pause_invalid(uow, schedule, handler, now, reason):
    now_text = stamp(now)
    _record(uow, schedule, now_text, None, now_text, 'skipped_invalid', detail=reason)
    uow.repository(SCHEDULES, project_id=schedule['project_id']).update(
        schedule['id'], {'status': 'paused', 'paused_reason': reason, 'paused_by': None, 'next_at': None},
        expected_revision=schedule['revision'])
    if hasattr(handler, 'on_invalid'):
        handler.on_invalid(schedule, reason, uow)


class ScheduleEngine:
    def __init__(self, runtime, *, clock=None, interval: float = 2.0,
                 handlers: HandlerRegistry | None = None, changes=None):
        self.runtime = runtime
        self.database = runtime.database
        self.application = runtime.application
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.interval = interval
        self.handlers = handlers or default_handlers(runtime, clock=self._clock)
        self._wake = Event()
        self._stop = Event()
        self.thread: Thread | None = None
        if changes is not None:
            self.attach_changes(changes)

    def attach_changes(self, changes) -> None:
        changes.watch_tables((SCHEDULES,), kind=SCHEDULES)
        changes.add_listener(self._on_change)

    def _on_change(self, event):
        if event.get('operation') != ENGINE_OPERATION and SCHEDULES in event.get('kinds', ()):
            self._wake.set()

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        self.thread = Thread(target=self._loop, name='schedule-engine', daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self.thread is None:
            return
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise TimeoutError('Schedule engine is still draining')
        self.thread = None

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.tick()
            except DomainError as exc:
                if exc.code != 'maintenance':
                    LOG.warning('Schedule engine paused this pass: %s', exc.code)
            except Exception:
                LOG.exception('Schedule engine pass failed')
            if self._stop.is_set():
                break
            self._wake.wait(self.interval)

    def tick(self) -> list[dict]:
        """The read-only probe keeps idle ticks off the writer lock."""
        admission = getattr(self.application, 'writer_admission', None)
        with nullcontext() if admission is None else admission.writer():
            now = self._clock()
            with self.database.read() as uow:
                self.application.ensure_writes_open(uow)
                rows = uow.connection.execute(f'SELECT * {_DUE}', (stamp(now),)).fetchall()
                if not [row for row in rows if not self._waiting(uow, decode_row(row), now)]:
                    return []
            with self.database.transaction(operation=ENGINE_OPERATION) as uow:
                self.application.ensure_writes_open(uow)
                produced = self.pass_in_uow(uow, now=now)
        self._after_commit(produced)
        return produced

    def _waiting(self, uow, schedule, now):
        handler = self.handlers.get(schedule['action_kind'])
        if not getattr(handler, 'waits_while_busy', False) or schedule['next_at'] is None:
            return False
        try:
            due = next_due_slot(schedule['when_json'], schedule['last_slot'], schedule['next_at'], now)[0]
            if due is None or not handler.busy(schedule, uow):
                return False
            return _already_waiting(uow, schedule['id'], stamp(_reported(handler, schedule, due)))
        except Exception:  # anything unclear is left to the full pass
            return False

    def _after_commit(self, produced):
        if not produced:
            return
        for handler in {id(h): h for h in self.handlers._handlers.values()}.values():
            hook = getattr(handler, 'after_commit', None)
            if hook is not None:
                try:
                    hook(produced, self.runtime)
                except Exception:
                    LOG.debug('Schedule handler after-commit hook failed', exc_info=True)

    def pass_in_uow(self, uow, *, now: datetime | None = None) -> list[dict]:
        now = now or self._clock()
        produced = []
        for row in uow.connection.execute(f'SELECT id {_DUE}', (stamp(now),)).fetchall():
            isolated(uow, 'Schedule engine',
                     lambda identity=row['id']: produced.extend(self._process(uow, identity, now)),
                     savepoint='schedule_engine_item')
        return produced

    def _process(self, uow, identity, now):
        schedule = decode_row(uow.connection.execute(f'SELECT * FROM {SCHEDULES} WHERE id=?', (identity,)).fetchone())
        if schedule is None or schedule['status'] != 'active':
            return []
        handler = self.handlers.get(schedule['action_kind'])
        if handler is None:
            _pause_invalid(uow, schedule, None, now, f"Unsupported action kind: {schedule['action_kind']}")
            return []
        try:
            handler.validate(schedule['action_ref_json'], None, uow)
        except DomainError as error:
            _pause_invalid(uow, schedule, handler, now, error.message)
            return []
        when, fired_at = schedule['when_json'], stamp(now)
        policy = getattr(handler, 'on_exhausted', 'end')
        limit = when.get('max_occurrences')
        if limit is not None and schedule['occurrence_count'] >= limit:
            _exhaust(uow, identity, policy)
            return []
        try:
            if schedule['next_at'] is None:
                first = handler.first_slot(schedule, now)
                if first.invalid_detail is not None:
                    at = parse_instant(when['at'])
                    _record(uow, schedule, stamp(at), wall_slot_for(at, when.get('timezone')), fired_at,
                            'skipped_invalid', detail=first.invalid_detail)
                    _exhaust(uow, identity, policy)
                    return []
                if first.fire_slot is None:
                    uow.connection.execute(f'UPDATE {SCHEDULES} SET last_slot=?, next_at=? WHERE id=?',
                                           (_text(first.last_slot) or schedule['last_slot'], _text(first.next_at), identity))
                    return []
                due, skipped, following, end = first.fire_slot, 0, first.next_at, first.end
            else:
                due, skipped, following, end = next_due_slot(when, schedule['last_slot'], schedule['next_at'], now)
                if due is None:
                    if end:
                        _exhaust(uow, identity, policy)
                    else:
                        uow.connection.execute(f'UPDATE {SCHEDULES} SET next_at=? WHERE id=?', (_text(following), identity))
                    return []
        except (RoutineError, ValueError, KeyError, TypeError) as error:
            _pause_invalid(uow, schedule, handler, now, f'Its time cannot be read: {error}')
            return []

        reported = _reported(handler, schedule, due)
        slot_text, wall_slot = stamp(reported), wall_slot_for(reported, when.get('timezone'))
        produced, detail = None, None
        if handler.busy(schedule, uow):
            if getattr(handler, 'waits_while_busy', False):
                # The cursor stays, so the passed slot fires once the job ends; one row per distinct slot.
                if not _already_waiting(uow, identity, slot_text):
                    _record(uow, schedule, slot_text, wall_slot, fired_at, 'skipped_overlap', skipped)
                return []
            outcome = 'skipped_overlap'
        else:
            try:
                with savepoint(uow, 'schedule_claim'):
                    produced, outcome = handler.claim(schedule, reported, uow)
            except Exception as error:  # recorded, and the cursor still advances
                produced, outcome, detail = None, 'claim_failed', str(error) or type(error).__name__
        _record(uow, schedule, slot_text, wall_slot, fired_at, outcome, skipped, produced, detail)

        count = schedule['occurrence_count'] + (outcome == 'claimed')
        status, reason, next_at = 'active', schedule['paused_reason'], _text(following)
        if end or (limit is not None and count >= limit):
            (status, reason), next_at = _exhausted(policy, reason), None
        uow.connection.execute(
            f'UPDATE {SCHEDULES} SET last_slot=?, next_at=?, occurrence_count=?, status=?, paused_reason=? WHERE id=?',
            (stamp(due), next_at, count, status, reason, identity))
        return [produced] if outcome == 'claimed' and produced is not None else []
