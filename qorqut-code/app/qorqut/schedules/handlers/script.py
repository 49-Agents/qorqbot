"""Script action handler for the unified scheduling engine: a routine is a registered typed program run by the job workers.

The schedule (``action_kind='script'``, ``action_ref_json={"routine_id": id}``) holds the timing and status; ``routines`` holds the
program, arguments and target. A firing queues one ``routine_runs`` + ``jobs`` pair per eligible target (the root, the owning
project, or each authorized active project) and records each target's cursor in ``routine_slots``, so an unfinished target resumes
first. The job workers run the jobs; the engine is the only scheduler."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.background.schedule import next_slot, zone
from qorqut_operations.background.schedule import stamp as slot_stamp
from qorqut_operations.contracts import DomainError

from qorqut_operations.routines import runs
from qorqut.schedules.scripts import service_for
from qorqut.schedules.schema import SCHEDULES
from qorqut.schedules.timing import FirstSlotDecision, next_non_fold_slot, prev_non_fold_slot
from qorqut.workflow_runs import inbox

MISSED_CAP = 10000
TERMINAL = ('succeeded', 'failed', 'cancelled')


class ScriptScheduleHandler:
    """Handles ``action_kind = 'script'`` schedules inside the engine's write unit."""

    on_exhausted = 'end'
    keeps_cursor_on_pause = True

    def __init__(self, runtime=None, *, clock=None):
        self.runtime = runtime
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def service(self):
        return service_for(self.runtime)

    def validate(self, ref: dict, ctx, uow) -> None:
        """The routine can run now: its program is registered and allowed, its arguments and authority hold, and it has somewhere to
        run. A schedule with no cursor yet (new, retimed, resumed) also has each target's cursor set to the current slot here, the
        baseline that keeps a new time from firing at once."""
        row = self.service.runnable(uow, ref['routine_id'])
        next_at = uow.connection.execute(f'SELECT next_at FROM {SCHEDULES} WHERE id=?', (ref['routine_id'],)).fetchone()
        if next_at is not None and next_at[0] is None:
            self.service.baseline(uow, row, self._clock().replace(second=0, microsecond=0))

    def first_slot(self, schedule: dict, now: datetime) -> FirstSlotDecision:
        """Today's baseline rule: a new or changed time never fires at once (no grace)."""
        when = schedule['when_json']
        cron, tz = when['cron'], when['timezone']
        return FirstSlotDecision(fire_slot=None, last_slot=prev_non_fold_slot(cron, now, tz),
                                 next_at=next_non_fold_slot(cron, now, tz))

    waits_while_busy = True

    def busy(self, schedule: dict, uow) -> bool:
        """A job of this routine is queued or running for any target: the slot is coalesced into the next."""
        return runs.active_job(uow, schedule['action_ref_json']['routine_id'])

    def claim(self, schedule: dict, slot: datetime, uow) -> tuple[dict, str]:
        """The slot body of the removed routines tick, per target: a target seen for the first time only gets its cursor, an
        unfinished target runs first at its recorded slot, and the others run the latest slot with the slots passed over counted."""
        service = self.service
        row = service.runnable(uow, schedule['action_ref_json']['routine_id'])
        context, targets = row['context'], row['targets']
        if not targets:
            return {'routine_id': row['id'], 'reason': 'no active project to run in'}, 'skipped_invalid'
        when = row['when']
        tz = when['timezone']
        slot_text = slot_stamp(slot)
        wall = slot.astimezone(zone(tz)).strftime('%Y-%m-%dT%H:%M')
        repo = uow.repository('routine_slots')
        unfinished = False
        for target in targets:
            prior = repo.get({'namespace': row['namespace'], 'routine_id': row['id'], 'target_namespace': target or 'global'})
            if prior and prior['state_json'].get('done') is False and not prior['state_json'].get('job_id'):
                unfinished = True
        builder = PlanBuilder(context, 'schedules_run_now', {'routine_id': row['id']}, 'Run scheduled routine',
                              namespace='global' if row['scope'] == 'global' else 'project:' + (row['project_id'] or ''))
        job_ids, run_ids = [], []
        for target in targets:
            key = {'namespace': row['namespace'], 'routine_id': row['id'], 'target_namespace': target or 'global'}
            prior = repo.get(key)
            if prior is None:
                repo.insert({**key, 'schedule_revision': row['revision'], 'slot': slot_text, 'wall_slot': wall,
                             'state_json': {'first_seen': True, 'done': True}})
                continue
            waiting = prior['state_json'].get('done') is False and not prior['state_json'].get('job_id')
            if unfinished and not waiting:
                continue
            if waiting:
                fire, fire_wall = prior['slot'], prior['wall_slot']
                missed, capped = prior['state_json'].get('missed', 0), prior['state_json'].get('missed_capped', False)
            else:
                if slot_text <= prior['slot'] or wall <= prior['wall_slot']:
                    continue
                missed, cursor = 0, next_slot(when['cron'], prior['slot'], tz)
                while cursor < slot and missed < MISSED_CAP:
                    if not cursor.astimezone(zone(tz)).fold:
                        missed += 1
                    cursor = next_slot(when['cron'], cursor, tz)
                fire, fire_wall, capped = slot_text, wall, cursor < slot
                prior = repo.update(key, {'slot': fire, 'wall_slot': fire_wall,
                                          'state_json': {'done': False, 'missed': missed, 'missed_capped': capped}},
                                    expected_revision=prior['revision'])
            job_id, run_id = runs.add_run(service.programs, builder, row, target, uow, trigger='schedule', slot=fire, missed=missed)
            job_ids.append(job_id)
            run_ids.append(run_id)
            apply_records(context, builder.build(), uow)
            builder = PlanBuilder(context, 'schedules_run_now', {'routine_id': row['id']}, 'Run scheduled routine',
                                  namespace=builder.namespace)
            repo.update(key, {'slot': fire, 'wall_slot': fire_wall,
                              'state_json': {'job_id': job_id, 'done': False, 'missed': missed, 'missed_capped': capped}},
                        expected_revision=prior['revision'])
        if not job_ids:
            # Only first cursors were set (a project that appeared since the last slot): nothing ran, so nothing is counted.
            return {'routine_id': row['id'], 'reason': 'no target was due; cursors were set'}, 'skipped_invalid'
        return {'routine_run_ids': run_ids, 'job_ids': job_ids}, 'claimed'

    @staticmethod
    def after_commit(produced: list, runtime) -> None:
        """The job workers poll; wake them now so a claimed run starts at once."""
        if any(isinstance(ref, dict) and 'job_ids' in ref for ref in produced):
            background = getattr(runtime, 'background', None)
            if background is not None:
                background.kick()

    def describe(self, ref: dict) -> str:
        return f"Routine {(ref or {}).get('routine_id', '')}".strip()

    def result(self, produced_ref: dict, uow) -> dict | None:
        """Aggregate the states and USD cost of the runs a firing queued."""
        ids = (produced_ref or {}).get('routine_run_ids') or []
        if not ids:
            return None
        marks = ','.join('?' for _ in ids)
        rows = uow.connection.execute(
            f"SELECT state, COALESCE(json_extract(cost_json,'$.usd'),0) FROM routine_runs WHERE id IN ({marks})", ids).fetchall()
        if not rows:
            return None
        states = [row[0] for row in rows]
        cost = round(sum(row[1] for row in rows), 8)
        if any(state not in TERMINAL for state in states):
            status, state = 'pending', 'running'
        elif all(state == 'succeeded' for state in states):
            status, state = 'done', 'succeeded'
        else:
            status, state = 'failed', 'failed' if 'failed' in states else 'cancelled'
        done = sum(1 for state_ in states if state_ == 'succeeded')
        summary = f'{done} of {len(states)} run{"s" if len(states) != 1 else ""} succeeded'
        return {'status': status, 'state': state, 'summary': summary, 'cost': {'usd': cost}}

    def on_invalid(self, schedule: dict, reason: str, uow) -> None:
        """Tell Ordubashy when an active routine is paused by the engine."""
        inbox.tell_coordinator(uow, inbox.SCHEDULE_PAUSED, schedule['id'],
                               f'The schedule {schedule["id"]} ({schedule["name"]}) was paused: {reason}')
