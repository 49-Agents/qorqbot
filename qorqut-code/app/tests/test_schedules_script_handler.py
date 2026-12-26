"""The ``script`` schedule handler and the script service: nothing runs twice, pauses with reasons, edit, manual run, stop."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from qorqut_operations.background.programs import ProgramPending
from qorqut_operations.contracts import DomainError

from background_fixture import WriteUnits, build, context, project, rows, routine

T0 = datetime(2026, 11, 1, 9, 0, 30, tzinfo=timezone.utc)


def at(hour, minute, second=5):
    return datetime(2026, 11, 1, hour, minute, second, tzinfo=timezone.utc)


class ScriptHandler(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fixture = build(Path(folder.name), scope_kinds=('global', 'project'))
        self.addCleanup(self.fixture.database.close)

    def schedule(self, identity):
        row, = rows(self.fixture.database, 'SELECT * FROM schedules WHERE id=?', identity)
        return row

    def firings(self, identity):
        return [row['claim_outcome'] for row in rows(
            self.fixture.database, 'SELECT claim_outcome FROM schedule_firings WHERE schedule_id=? ORDER BY slot', identity)]

    def jobs(self):
        return rows(self.fixture.database, 'SELECT id,state FROM jobs ORDER BY id')

    def test_a_routine_with_a_queued_job_gets_no_second_job_when_its_slot_passes(self):
        identity = routine(self.fixture, '*/10 * * * *')
        self.fixture.tick(T0)
        first = self.fixture.tick(at(9, 10))
        self.assertEqual(len(first), 1)
        # The job is still queued (as at an upgrade that finds one): the next slots start nothing, the cursor moves on.
        self.assertEqual(self.fixture.tick(at(9, 20)), [])
        self.assertEqual(self.fixture.tick(at(9, 30)), [])
        self.assertEqual([job['id'] for job in self.jobs()], first)
        # One skipped_overlap row per distinct slot; the cursor stays so the slot fires once when the job ends.
        self.assertEqual(self.firings(identity), ['claimed', 'skipped_overlap', 'skipped_overlap'])
        self.assertEqual(self.schedule(identity)['last_slot'], '2026-11-01T09:10:00.000000Z')
        self.fixture.tick(at(9, 31))
        self.assertEqual(self.firings(identity), ['claimed', 'skipped_overlap', 'skipped_overlap'])

    def test_a_script_waiting_behind_a_job_with_its_row_written_opens_no_write_unit(self):
        identity = routine(self.fixture, '*/10 * * * *')
        self.fixture.tick(T0)
        self.assertEqual(len(self.fixture.tick(at(9, 10))), 1)
        self.assertEqual(self.fixture.tick(at(9, 20)), [])        # the wait is written once
        self.assertEqual(self.firings(identity), ['claimed', 'skipped_overlap'])
        units = WriteUnits(self.fixture.database)
        for minute in (21, 22, 25):
            self.assertEqual(self.fixture.tick(at(9, minute)), [])
        self.assertEqual(units.take()[0], [])                      # the read probe found nothing to do
        self.assertEqual(self.firings(identity), ['claimed', 'skipped_overlap'])
        self.fixture.tick(at(9, 30))                               # a new slot is a new row
        self.assertEqual(self.firings(identity), ['claimed', 'skipped_overlap', 'skipped_overlap'])

    def test_a_schedule_is_paused_with_its_reason_when_its_project_is_archived(self):
        owner_project = project(self.fixture, 'alpha')
        identity = routine(self.fixture, '*/10 * * * *', target='project', project_id=owner_project)
        with self.fixture.database.transaction() as uow:
            uow.connection.execute("UPDATE projects SET archived_at='2026-11-01T09:05:00Z' WHERE id=?", (owner_project,))
        self.fixture.tick(T0)
        self.assertEqual(self.fixture.tick(at(9, 10)), [])
        row = self.schedule(identity)
        self.assertEqual((row['status'], row['paused_reason']), ('paused', 'Its project is archived'))
        self.assertEqual(self.jobs(), [])

    def test_an_each_project_routine_with_no_project_stays_active_and_its_slot_passes_with_a_firing_row(self):
        identity = routine(self.fixture, '*/10 * * * *', target='each-project')
        self.fixture.tick(T0)
        self.assertEqual(self.fixture.tick(at(9, 10)), [])
        row = self.schedule(identity)
        self.assertEqual((row['status'], row['paused_reason']), ('active', None))
        self.assertEqual(self.firings(identity), ['skipped_invalid'])
        self.assertEqual(self.jobs(), [])
        project(self.fixture, 'late')                            # a project appears: baseline, then it fires
        self.assertEqual(self.fixture.tick(at(9, 20)), [])
        self.assertEqual(len(self.fixture.tick(at(9, 30))), 1)

    def test_a_schedule_whose_program_is_gone_is_paused_not_run(self):
        identity = routine(self.fixture, '*/10 * * * *')
        with self.fixture.database.transaction() as uow:
            uow.connection.execute("UPDATE routines SET job_kind='gone.program' WHERE id=?", (identity,))
        self.fixture.tick(T0)
        self.assertEqual(self.fixture.tick(at(9, 10)), [])
        row = self.schedule(identity)
        self.assertEqual(row['status'], 'paused')
        self.assertIn('program', row['paused_reason'])

    def test_an_edit_that_changes_the_time_baselines_again_and_an_edit_of_the_text_does_not(self):
        identity = routine(self.fixture, '*/10 * * * *')
        self.fixture.tick(T0)
        context_ = context(self.fixture)
        definition = {'name': 'Renamed', 'program': 'example.idle_check', 'arguments': {}, 'target': 'root', 'timeout_seconds': 60}
        with self.fixture.database.transaction() as uow:
            self.fixture.service.edit(uow, context_, identity, definition, None, now=at(9, 1))
        self.assertEqual(self.schedule(identity)['last_slot'], '2026-11-01T09:00:00.000000Z')
        with self.fixture.database.transaction() as uow:
            self.fixture.service.edit(uow, context_, identity, definition, {'kind': 'cron', 'cron': '*/5 * * * *', 'timezone': 'UTC'},
                                      now=at(9, 2))
        row = self.schedule(identity)
        self.assertEqual((row['last_slot'], row['next_at']), (None, None))
        self.assertEqual(self.fixture.tick(at(9, 3)), [])       # retimed: it never fires at once
        self.assertEqual(len(self.fixture.tick(at(9, 5))), 1)

    def test_a_manual_run_is_refused_while_a_job_is_active_and_stop_cancels_it(self):
        identity = routine(self.fixture, '0 0 1 1 *')
        context_ = context(self.fixture)
        with self.fixture.database.transaction() as uow:
            made = self.fixture.service.manual_run(uow, context_, identity)
        self.assertEqual(len(made['job_ids']), 1)
        with self.assertRaises(DomainError) as refused:
            with self.fixture.database.transaction() as uow:
                self.fixture.service.manual_run(uow, context_, identity)
        self.assertEqual(refused.exception.code, 'busy')
        with self.fixture.database.transaction() as uow:
            stopped = self.fixture.service.stop(uow, context_, identity, made['job_ids'][0])
        self.assertEqual(stopped['state'], 'cancel_requested')
        self.assertEqual(rows(self.fixture.database, 'SELECT state FROM jobs')[0]['state'], 'cancel_requested')

    def test_a_stop_while_the_program_runs_holds_when_the_job_is_put_back_in_the_queue(self):
        def restart():
            self.background._stop.set()
            raise DomainError('service_stopping', 'Background service is stopping')

        def busy():
            raise DomainError('busy', 'Another writer is active', retryable=True)
        for name, leave in (('pending', ProgramPending), ('restart', restart), ('busy', busy)):
            with self.subTest(name):
                calls = []

                def run(control, arguments):
                    calls.append(arguments)
                    with fixture.database.transaction() as uow:
                        fixture.service.stop(uow, context(fixture), identity, job)
                    return leave()
                folder = tempfile.TemporaryDirectory()
                self.addCleanup(folder.cleanup)
                fixture = build(Path(folder.name), run=run)
                self.addCleanup(fixture.database.close)
                self.background = fixture.background
                identity = routine(fixture, '0 0 1 1 *')
                with fixture.database.transaction() as uow:
                    job, = fixture.service.manual_run(uow, context(fixture), identity)['job_ids']
                fixture.background.run_one(job)
                self.assertEqual(rows(fixture.database, 'SELECT state FROM jobs'), [{'state': 'cancel_requested'}])
                self.background._stop.clear()
                # The next pass ends it at once and the program is not started again.
                fixture.background.run_one()
                self.assertEqual(rows(fixture.database, 'SELECT state FROM jobs'), [{'state': 'cancelled'}])
                self.assertEqual(rows(fixture.database, 'SELECT state FROM routine_runs'), [{'state': 'cancelled'}])
                self.assertEqual(calls, [{}])

    def test_a_cron_without_a_zone_or_an_unknown_program_is_refused_before_anything_is_written(self):
        context_ = context(self.fixture)
        good = {'name': 'X', 'program': 'example.idle_check', 'arguments': {}, 'target': 'root'}
        with self.assertRaises(DomainError):
            with self.fixture.database.transaction() as uow:
                self.fixture.service.create(uow, context_, good, {'kind': 'cron', 'cron': '* * * * *', 'timezone': 'Nowhere/Land'})
        with self.assertRaises(DomainError):
            with self.fixture.database.transaction() as uow:
                self.fixture.service.create(uow, context_, {**good, 'program': 'no.such'},
                                            {'kind': 'cron', 'cron': '* * * * *', 'timezone': 'UTC'})
        self.assertEqual(rows(self.fixture.database, 'SELECT id FROM routines'), [])
        self.assertEqual(rows(self.fixture.database, "SELECT id FROM schedules WHERE action_kind='script'"), [])


if __name__ == '__main__':
    unittest.main()
