"""Characterization of how routines fire, pinned before they moved onto the engine's ``script`` kind.

Every expected value below was taken from what ``background/routines.py`` ``RoutineScheduler`` did then. The
same behaviour must hold through the engine: only ``Driver`` (how a routine is made and how time is passed) is plumbing and
may change; the expected outcomes may not. Things that look odd are kept and noted in place."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from background_fixture import build, project, rows, routine

FIRST_SEEN = {'first_seen': True, 'done': True}
T0 = datetime(2026, 11, 1, 9, 0, 30, tzinfo=timezone.utc)


def at(hour, minute, second=5):
    return datetime(2026, 11, 1, hour, minute, second, tzinfo=timezone.utc)


class Driver:
    """The plumbing: make a routine and let time pass. Everything the tests assert is read from routine_slots, routine_runs
    and jobs, which the engine keeps."""

    def __init__(self, fixture):
        self.fixture = fixture

    def make(self, schedule, *, target='root', project_id=None):
        return routine(self.fixture, schedule, target=target, project_id=project_id)

    def set_status(self, identity, status):
        with self.fixture.database.transaction() as uow:
            uow.connection.execute('UPDATE schedules SET status=? WHERE id=?', (status, identity))

    def tick(self, now):
        """Pass time to ``now``; the job ids queued by it."""
        return self.fixture.tick(now)


class Characterization(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fixture = build(Path(folder.name), scope_kinds=('global', 'project'))
        self.addCleanup(self.fixture.database.close)
        self.driver = Driver(self.fixture)

    def slots(self):
        return {row['target_namespace']: (row['slot'], json.loads(row['state_json'])) for row in
                rows(self.fixture.database, 'SELECT target_namespace,slot,state_json FROM routine_slots')}

    def jobs(self):
        return rows(self.fixture.database, 'SELECT id,state,project_id FROM jobs ORDER BY project_id, id')

    def finish(self, *job_ids):
        with self.fixture.database.transaction() as uow:
            for identity in job_ids:
                uow.connection.execute("UPDATE jobs SET state='succeeded' WHERE id=?", (identity,))

    def test_a_new_schedule_does_not_fire_at_once_and_fires_at_its_next_slot(self):
        self.driver.make('*/10 * * * *')
        self.assertEqual(self.driver.tick(T0), [])
        self.assertEqual(self.slots(), {'global': ('2026-11-01T09:00:00Z', FIRST_SEEN)})
        self.assertEqual(self.driver.tick(at(9, 9)), [])
        self.assertEqual(self.jobs(), [])
        queued = self.driver.tick(at(9, 10))
        self.assertEqual(len(queued), 1)
        self.assertEqual(self.slots()['global'][0], '2026-11-01T09:10:00Z')

    def test_one_missed_slot_is_caught_up_once_with_the_latest_slot(self):
        self.driver.make('*/10 * * * *')
        self.driver.tick(T0)
        # Down over 09:10; back at 09:20:05. The latest slot fires once and one slot is counted as missed.
        queued = self.driver.tick(at(9, 20))
        self.assertEqual(len(queued), 1)
        slot, state = self.slots()['global']
        self.assertEqual(slot, '2026-11-01T09:20:00Z')
        self.assertEqual(state, {'job_id': queued[0], 'done': False, 'missed': 1, 'missed_capped': False})
        run, = rows(self.fixture.database, "SELECT trigger,slot,state,json_extract(result_json,'$.missed') AS missed FROM routine_runs")
        self.assertEqual(run, {'trigger': 'schedule', 'slot': '2026-11-01T09:20:00Z', 'state': 'queued', 'missed': 1})

    def test_several_missed_slots_are_coalesced_into_one_run(self):
        self.driver.make('*/10 * * * *')
        self.driver.tick(T0)
        queued = self.driver.tick(at(10, 0))
        self.assertEqual(len(queued), 1)
        slot, state = self.slots()['global']
        self.assertEqual(slot, '2026-11-01T10:00:00Z')
        self.assertEqual(state['missed'], 5)
        self.assertEqual(len(rows(self.fixture.database, 'SELECT id FROM routine_runs')), 1)

    def test_an_active_job_blocks_the_slot_for_every_target(self):
        one, two = project(self.fixture, 'one'), project(self.fixture, 'two')
        self.driver.make('*/10 * * * *', target='each-project')
        self.driver.tick(T0)
        first = self.driver.tick(at(9, 10))
        self.assertEqual(len(first), 2)
        self.assertEqual({job['project_id'] for job in self.jobs()}, {one, two})
        before = self.slots()
        # One project's job is still pending, so the 09:20 slot starts nothing for either project and the cursor stays.
        self.finish(next(job['id'] for job in self.jobs() if job['project_id'] == one))
        self.assertEqual(self.driver.tick(at(9, 20)), [])
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(self.slots(), before)
        # Once nothing is active, the next slot fires for both again, counting the blocked one as missed.
        self.finish(next(job['id'] for job in self.jobs() if job['project_id'] == two))
        later = self.driver.tick(at(9, 30))
        self.assertEqual(len(later), 2)
        self.assertEqual({slot for slot, _ in self.slots().values()}, {'2026-11-01T09:30:00Z'})
        self.assertEqual([state['missed'] for _, state in self.slots().values()], [1, 1])

    def test_a_slot_that_passed_while_the_job_ran_fires_once_right_after_the_job_ends(self):
        self.driver.make('*/10 * * * *')
        self.driver.tick(T0)
        first = self.driver.tick(at(9, 10))
        self.assertEqual(len(first), 1)
        self.assertEqual(self.driver.tick(at(9, 20)), [])        # busy: the 09:20 slot passes, nothing starts
        self.assertEqual(self.driver.tick(at(9, 21)), [])        # still busy: no new firing row for the same slot
        self.assertEqual(self.slots()['global'][0], '2026-11-01T09:10:00Z')
        self.finish(first[0])
        queued = self.driver.tick(at(9, 22))                     # at once, not at the 09:30 slot
        self.assertEqual(len(queued), 1)
        slot, state = self.slots()['global']
        self.assertEqual((slot, state['missed']), ('2026-11-01T09:20:00Z', 0))

    def test_each_project_fans_out_one_job_per_project_and_resumes_an_unfinished_target_first(self):
        one, two = project(self.fixture, 'one'), project(self.fixture, 'two')
        self.driver.make('*/10 * * * *', target='each-project')
        self.driver.tick(T0)
        self.assertEqual(self.slots(), {one: ('2026-11-01T09:00:00Z', FIRST_SEEN),
                                        two: ('2026-11-01T09:00:00Z', FIRST_SEEN)})
        # An imported cursor that was claimed but never started: project one waits at its recorded 09:10 slot (missed 2).
        with self.fixture.database.transaction() as uow:
            uow.connection.execute(
                "UPDATE routine_slots SET slot='2026-11-01T09:10:00Z', wall_slot='2026-11-01T09:10', "
                "state_json='{\"done\":false,\"missed\":2,\"missed_capped\":false}' WHERE target_namespace=?", (one,))
        # The next slot is 09:20. The unfinished target runs first, at its own recorded slot, and the other target waits.
        first = self.driver.tick(at(9, 20))
        self.assertEqual(len(first), 1)
        job, = self.jobs()
        self.assertEqual(job['project_id'], one)
        run, = rows(self.fixture.database, "SELECT project_id,slot,json_extract(result_json,'$.missed') AS missed FROM routine_runs")
        self.assertEqual(run, {'project_id': one, 'slot': '2026-11-01T09:10:00Z', 'missed': 2})
        self.assertEqual(self.slots()[two], ('2026-11-01T09:00:00Z', FIRST_SEEN))
        # With that job finished, the rest of the slot goes out: both projects at the 09:20 slot.
        self.finish(job['id'])
        rest = self.driver.tick(at(9, 30))
        self.assertEqual(len(rest), 2)
        self.assertEqual({slot for slot, _ in self.slots().values()}, {'2026-11-01T09:30:00Z'})

    def test_slots_passing_while_paused_are_caught_up_once_on_resume(self):
        identity = self.driver.make('*/10 * * * *')
        self.driver.tick(T0)
        self.finish(*self.driver.tick(at(9, 10)))
        self.driver.set_status(identity, 'paused')
        self.assertEqual(self.driver.tick(at(9, 45)), [])
        self.assertEqual(self.slots()['global'][0], '2026-11-01T09:10:00Z')
        # The cursor was kept: resuming fires the latest slot once, at once, and counts the slots it passed over.
        self.driver.set_status(identity, 'active')
        queued = self.driver.tick(at(9, 46))
        self.assertEqual(len(queued), 1)
        slot, state = self.slots()['global']
        self.assertEqual((slot, state['missed']), ('2026-11-01T09:40:00Z', 2))

    def test_an_archived_project_is_skipped_and_only_the_others_run(self):
        live = project(self.fixture, 'live')
        gone = project(self.fixture, 'gone', archived=True)
        owned = self.driver.make('*/10 * * * *', target='project', project_id=gone)
        every = self.driver.make('*/10 * * * *', target='each-project')
        self.driver.tick(T0)
        queued = self.driver.tick(at(9, 10))
        self.assertEqual(len(queued), 1)
        self.assertEqual([job['project_id'] for job in self.jobs()], [live])
        self.assertEqual(rows(self.fixture.database, 'SELECT DISTINCT routine_id FROM routine_slots'), [{'routine_id': every}])
        self.assertEqual(rows(self.fixture.database, 'SELECT id FROM routine_runs WHERE routine_id=?', owned), [])


if __name__ == '__main__':
    unittest.main()
