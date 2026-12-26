from qorqut_operations.application.plans import PlanBuilder, apply_records
from qorqut_operations.background.schedule import next_slot, zone
from qorqut_operations.background.schedule import stamp as slot_stamp
from qorqut_operations.routines import runs

from qorqut.schedules.handlers import report_paused, run_result, utc_now
from qorqut.schedules.schema import SCHEDULES
from qorqut.schedules.scripts import service_for, slot_key
from qorqut.schedules.timing import FirstSlotDecision, next_non_fold_slot, prev_non_fold_slot, wall_slot_for

MISSED_CAP = 10000
TERMINAL = ('succeeded', 'failed', 'cancelled')


class ScriptScheduleHandler:
    on_exhausted = 'end'
    keeps_cursor_on_pause = True
    waits_while_busy = True
    on_invalid = staticmethod(report_paused)

    def __init__(self, runtime=None, *, clock=None):
        self.runtime = runtime
        self._clock = clock or utc_now

    @property
    def service(self):
        return service_for(self.runtime)

    def validate(self, ref, ctx, uow):
        """Also takes the cursor baseline of a schedule without ``next_at``."""
        row = self.service.runnable(uow, ref['routine_id'])
        found = uow.connection.execute(f'SELECT next_at FROM {SCHEDULES} WHERE id=?', (ref['routine_id'],)).fetchone()
        if found is not None and found[0] is None:
            self.service.baseline(uow, row, self._clock().replace(second=0, microsecond=0))

    def first_slot(self, schedule, now):
        cron, tz = schedule['when_json']['cron'], schedule['when_json']['timezone']
        return FirstSlotDecision(fire_slot=None, next_at=next_non_fold_slot(cron, now, tz),
                                 last_slot=prev_non_fold_slot(cron, now, tz))

    def busy(self, schedule, uow):
        return runs.active_job(uow, schedule['action_ref_json']['routine_id'])

    def claim(self, schedule, slot, uow):
        service = self.service
        row = service.runnable(uow, schedule['action_ref_json']['routine_id'])
        context, targets = row['context'], row['targets']
        if not targets:
            return {'routine_id': row['id'], 'reason': 'no active project to run in'}, 'skipped_invalid'
        cron, tz = row['when']['cron'], row['when']['timezone']
        slot_text, wall = slot_stamp(slot), wall_slot_for(slot, tz)
        repo = uow.repository('routine_slots')
        cursors = []
        for target in targets:
            key = slot_key(row, target)
            prior = repo.get(key)
            state = prior['state_json'] if prior else {}
            cursors.append((target, key, prior, state.get('done') is False and not state.get('job_id')))
        resuming = any(unqueued for *_, unqueued in cursors)
        job_ids, run_ids = [], []
        for target, key, prior, unqueued in cursors:
            if prior is None:
                repo.insert({**key, 'schedule_revision': row['revision'], 'slot': slot_text, 'wall_slot': wall,
                             'state_json': {'first_seen': True, 'done': True}})
                continue
            if unqueued:
                fire = {'slot': prior['slot'], 'wall_slot': prior['wall_slot']}
                missed = prior['state_json'].get('missed', 0)
                capped = prior['state_json'].get('missed_capped', False)
            elif resuming or slot_text <= prior['slot'] or wall <= prior['wall_slot']:
                continue
            else:
                missed, cursor = 0, next_slot(cron, prior['slot'], tz)
                while cursor < slot and missed < MISSED_CAP:
                    missed += not cursor.astimezone(zone(tz)).fold
                    cursor = next_slot(cron, cursor, tz)
                fire, capped = {'slot': slot_text, 'wall_slot': wall}, cursor < slot
                prior = repo.update(key, {**fire, 'state_json': {'done': False, 'missed': missed, 'missed_capped': capped}},
                                    expected_revision=prior['revision'])
            builder = PlanBuilder(context, 'schedules_run_now', {'routine_id': row['id']}, 'Run scheduled routine',
                                  namespace='global' if row['scope'] == 'global' else 'project:' + (row['project_id'] or ''))
            job_id, run_id = runs.add_run(service.programs, builder, row, target, uow, trigger='schedule',
                                          slot=fire['slot'], missed=missed)
            job_ids.append(job_id)
            run_ids.append(run_id)
            apply_records(context, builder.build(), uow)
            repo.update(key, {**fire, 'state_json': {'job_id': job_id, 'done': False, 'missed': missed,
                                                     'missed_capped': capped}}, expected_revision=prior['revision'])
        if not job_ids:
            return {'routine_id': row['id'], 'reason': 'no target was due; cursors were set'}, 'skipped_invalid'
        return {'routine_run_ids': run_ids, 'job_ids': job_ids}, 'claimed'

    @staticmethod
    def after_commit(produced, runtime):
        if any(isinstance(ref, dict) and 'job_ids' in ref for ref in produced):
            background = getattr(runtime, 'background', None)
            if background is not None:
                background.kick()

    def describe(self, ref):
        return f"Routine {(ref or {}).get('routine_id', '')}".strip()

    def result(self, produced_ref, uow):
        ids = (produced_ref or {}).get('routine_run_ids') or []
        if not ids:
            return None
        rows = uow.connection.execute(
            "SELECT state, COALESCE(json_extract(cost_json,'$.usd'),0) FROM routine_runs "
            f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        if not rows:
            return None
        states = [row[0] for row in rows]
        done = states.count('succeeded')
        if any(state not in TERMINAL for state in states):
            status, state = 'pending', 'running'
        elif done == len(states):
            status, state = 'done', 'succeeded'
        else:
            status, state = 'failed', 'failed' if 'failed' in states else 'cancelled'
        summary = f'{done} of {len(states)} run{"s" if len(states) != 1 else ""} succeeded'
        return run_result(status, state, summary, {'usd': round(sum(row[1] for row in rows), 8)})
