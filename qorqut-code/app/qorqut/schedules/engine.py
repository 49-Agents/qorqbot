"""Unified scheduling engine: single writer thread and bounded due-pass over ``schedules``."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import json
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


class ScheduleEngine:
    """Evaluates active ``schedules`` rows, claims due work via handlers, and records ``schedule_firings``."""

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
        """Wake early whenever another writer modifies ``schedules``."""
        changes.watch_tables((SCHEDULES,), kind=SCHEDULES)
        changes.add_listener(self._on_change)

    def _on_change(self, event: dict) -> None:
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
        thread = self.thread
        if thread is None:
            return
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError('Schedule engine is still draining')
        self.thread = None

    def _loop(self) -> None:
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
        """Run one pass: probe read-only first so idle ticks take no writer lock."""
        admission = getattr(self.application, 'writer_admission', None)
        with admission.writer() if admission is not None else nullcontext():
            now = self._clock()
            now_text = stamp(now)
            with self.database.read() as uow:
                self.application.ensure_writes_open(uow)
                due = [row for row in uow.connection.execute(
                    f"SELECT * FROM {SCHEDULES} WHERE status='active' AND (next_at IS NULL OR next_at <= ?) ORDER BY created_at, id",
                    (now_text,)).fetchall() if not self._waiting(uow, decode_row(row), now)]
                if not due:
                    return []
            with self.database.transaction(operation=ENGINE_OPERATION) as uow:
                self.application.ensure_writes_open(uow)
                produced = self.pass_in_uow(uow, now=now)
        self._after_commit(produced)
        return produced

    def _waiting(self, uow, schedule: dict, now: datetime) -> bool:
        """A schedule whose handler waits behind a busy job and has already recorded that wait for the slot now due: its pass would
        only find the same row again, so the read probe skips it and no write unit is opened for it (``_process`` stays correct
        without this)."""
        handler = self.handlers.get(schedule['action_kind'])
        if handler is None or not getattr(handler, 'waits_while_busy', False) or schedule['next_at'] is None:
            return False
        try:
            due_slot = next_due_slot(schedule['when_json'], schedule['last_slot'], schedule['next_at'], now)[0]
            if due_slot is None or not handler.busy(schedule, uow):
                return False
            reported = handler.reported_slot(schedule, due_slot) if hasattr(handler, 'reported_slot') else due_slot
            last = uow.connection.execute(
                f'SELECT slot, claim_outcome FROM {FIRINGS} WHERE schedule_id=? ORDER BY fired_at DESC, rowid DESC LIMIT 1',
                (schedule['id'],)).fetchone()
        except Exception:  # noqa: BLE001 - anything unclear is left to the full pass
            return False
        return last is not None and (last[0], last[1]) == (stamp(reported), 'skipped_overlap')

    def _after_commit(self, produced: list[dict]) -> None:
        """Tell each handler that has ``after_commit(produced, runtime)`` what its write unit claimed, once it has committed
        (never inside the transaction). A failing hook never fails the pass: the claimed work is already stored."""
        if not produced:
            return
        for handler in {id(h): h for h in self.handlers._handlers.values()}.values():
            hook = getattr(handler, 'after_commit', None)
            if hook is not None:
                try:
                    hook(produced, self.runtime)
                except Exception:  # noqa: BLE001
                    LOG.debug('Schedule handler after-commit hook failed', exc_info=True)

    def pass_in_uow(self, uow, *, now: datetime | None = None) -> list[dict]:
        """Process every active due (or ``next_at IS NULL``) schedule inside ``uow``, isolating each."""
        now = now or self._clock()
        now_text = stamp(now)
        rows = uow.connection.execute(
            f"SELECT id FROM {SCHEDULES} WHERE status='active' AND (next_at IS NULL OR next_at <= ?) ORDER BY created_at, id",
            (now_text,),
        ).fetchall()
        produced: list[dict] = []
        for row in rows:
            identity = row['id']
            isolated(uow, 'Schedule engine',
                     lambda identity=identity: produced.extend(self._process(uow, identity, now)),
                     savepoint='schedule_engine_item')
        return produced

    def _process(self, uow, identity: str, now: datetime) -> list[dict]:
        row = uow.connection.execute(f'SELECT * FROM {SCHEDULES} WHERE id=?', (identity,)).fetchone()
        schedule = decode_row(row)
        if schedule is None or schedule['status'] != 'active':
            return []
        handler = self.handlers.get(schedule['action_kind'])
        if handler is None:
            self._pause_invalid(uow, schedule, None, now, f"Unsupported action kind: {schedule['action_kind']}")
            return []
        try:
            handler.validate(schedule['action_ref_json'], None, uow)
        except DomainError as error:
            self._pause_invalid(uow, schedule, handler, now, error.message)
            return []

        when = schedule['when_json']
        on_exhausted = getattr(handler, 'on_exhausted', 'end')
        max_occurrences = when.get('max_occurrences')
        if max_occurrences is not None and schedule['occurrence_count'] >= max_occurrences:
            self._exhaust(uow, identity, on_exhausted)
            return []

        try:
            if schedule['next_at'] is None:
                decision = handler.first_slot(schedule, now)
                if decision.invalid_detail is not None:
                    self._record_expired_once(uow, schedule, when, now, decision.invalid_detail, on_exhausted)
                    return []
                if decision.fire_slot is None:
                    last_text = stamp(decision.last_slot) if decision.last_slot is not None else schedule['last_slot']
                    next_text = stamp(decision.next_at) if decision.next_at is not None else None
                    uow.connection.execute(
                        f'UPDATE {SCHEDULES} SET last_slot=?, next_at=? WHERE id=?',
                        (last_text, next_text, identity),
                    )
                    return []
                due_slot, skipped_count, following_dt, should_end = (
                    decision.fire_slot, 0, decision.next_at, decision.end
                )
            else:
                due_slot, skipped_count, following_dt, should_end = next_due_slot(
                    when, schedule['last_slot'], schedule['next_at'], now
                )
                if due_slot is None:
                    if should_end:
                        self._exhaust(uow, identity, on_exhausted)
                    else:
                        uow.connection.execute(
                            f'UPDATE {SCHEDULES} SET next_at=? WHERE id=?',
                            (stamp(following_dt) if following_dt is not None else None, identity),
                        )
                    return []
        except (RoutineError, ValueError, KeyError, TypeError) as error:
            self._pause_invalid(uow, schedule, handler, now, f'Its time cannot be read: {error}')
            return []

        reported = handler.reported_slot(schedule, due_slot) if hasattr(handler, 'reported_slot') else due_slot
        slot_text = stamp(reported)
        wall_slot = wall_slot_for(reported, when.get('timezone'))
        fired_at = stamp(now)

        if handler.busy(schedule, uow):
            if getattr(handler, 'waits_while_busy', False):
                # The cursor stays: the slot that passed while the job ran fires once when it ends (like downtime). One
                # skipped_overlap row per distinct slot, not one per pass.
                last = uow.connection.execute(
                    f'SELECT slot, claim_outcome FROM {FIRINGS} WHERE schedule_id=? ORDER BY fired_at DESC, rowid DESC LIMIT 1',
                    (identity,)).fetchone()
                if last is None or (last[0], last[1]) != (slot_text, 'skipped_overlap'):
                    self._insert_firing(uow, schedule, slot_text, wall_slot, fired_at, 'skipped_overlap', skipped_count, None, None)
                return []
            claim_outcome, produced_ref, detail = 'skipped_overlap', None, None
        else:
            try:
                with savepoint(uow, 'schedule_claim'):
                    produced_ref, claim_outcome = handler.claim(schedule, reported, uow)
                    detail = None
            except Exception as error:  # noqa: BLE001 - claim errors record claim_failed and advance cursor
                claim_outcome, produced_ref = 'claim_failed', None
                detail = str(error) or type(error).__name__

        self._insert_firing(uow, schedule, slot_text, wall_slot, fired_at,
                            claim_outcome, skipped_count, produced_ref, detail)

        occurrence_count = schedule['occurrence_count'] + (1 if claim_outcome == 'claimed' else 0)
        if max_occurrences is not None and occurrence_count >= max_occurrences:
            should_end = True
        if should_end:
            new_status, paused_reason, new_next_at = self._exhausted_fields(on_exhausted, schedule['paused_reason'])
        else:
            new_status = 'active'
            paused_reason = schedule['paused_reason']
            new_next_at = stamp(following_dt) if following_dt is not None else None
        uow.connection.execute(
            f'UPDATE {SCHEDULES} SET last_slot=?, next_at=?, occurrence_count=?, status=?, paused_reason=? WHERE id=?',
            (stamp(due_slot), new_next_at, occurrence_count, new_status, paused_reason, identity),
        )
        return [produced_ref] if claim_outcome == 'claimed' and produced_ref is not None else []

    def _insert_firing(self, uow, schedule: dict, slot: str, wall_slot: str | None, fired_at: str,
                       claim_outcome: str, skipped_count: int, produced_ref: dict | None,
                       detail: str | None) -> None:
        ref_json = canonical_bytes(produced_ref).decode('utf-8') if produced_ref is not None else None
        uow.connection.execute(
            f'INSERT INTO {FIRINGS}(id,schedule_id,schedule_revision,slot,wall_slot,fired_at,claim_outcome,'
            'skipped_count,produced_ref_json,detail) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (new_id(), schedule['id'], schedule['revision'], slot, wall_slot, fired_at,
             claim_outcome, skipped_count, ref_json, detail),
        )

    @staticmethod
    def _exhausted_fields(on_exhausted: str, current_reason: str | None) -> tuple[str, str | None, None]:
        if on_exhausted == 'pause':
            return 'paused', 'finished', None
        if on_exhausted == 'end':
            return 'ended', current_reason, None
        raise ValueError(f'Unsupported on_exhausted policy: {on_exhausted!r}')

    def _exhaust(self, uow, identity: str, on_exhausted: str) -> None:
        if on_exhausted == 'pause':
            uow.connection.execute(
                f"UPDATE {SCHEDULES} SET status='paused', paused_reason='finished', next_at=NULL WHERE id=?",
                (identity,),
            )
            return
        if on_exhausted == 'end':
            uow.connection.execute(f"UPDATE {SCHEDULES} SET status='ended', next_at=NULL WHERE id=?", (identity,))
            return
        raise ValueError(f'Unsupported on_exhausted policy: {on_exhausted!r}')

    def _record_expired_once(self, uow, schedule: dict, when: dict, now: datetime, detail: str,
                             on_exhausted: str = 'end') -> None:
        at = parse_instant(when['at'])
        self._insert_firing(
            uow, schedule, stamp(at), wall_slot_for(at, when.get('timezone')),
            stamp(now), 'skipped_invalid', 0, None, detail,
        )
        self._exhaust(uow, schedule['id'], on_exhausted)

    def _pause_invalid(self, uow, schedule: dict, handler, now: datetime, reason: str) -> None:
        now_text = stamp(now)
        self._insert_firing(uow, schedule, now_text, None, now_text, 'skipped_invalid', 0, None, reason)
        uow.repository(SCHEDULES, project_id=schedule['project_id']).update(
            schedule['id'],
            {'status': 'paused', 'paused_reason': reason, 'paused_by': None, 'next_at': None},
            expected_revision=schedule['revision'],
        )
        if handler is not None and hasattr(handler, 'on_invalid'):
            handler.on_invalid(schedule, reason, uow)


__all__ = ['ENGINE_OPERATION', 'ScheduleEngine']
