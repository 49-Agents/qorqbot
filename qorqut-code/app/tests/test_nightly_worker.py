"""The system worker of the nightly backup exists after a service start, on a fresh installation and on an older one.

The real service composition on a synthetic seeded instance (``test_backup_open_sessions.BackupCase``), with nothing connected.
No test here registers a worker itself, and no model is called."""
import no_real_clients  # noqa: F401 - before every product import

from test_backup_open_sessions import BackupCase, ORIGIN

PROGRAM = "maintenance.nightly"


class NightlyWorker(BackupCase):
    def serve(self, **options):
        """A started service as an owner's start makes it, with the capture thread stopped."""
        from qorqut.service.main import assemble
        runtime = assemble(self.export, paths=self.paths, origins=[ORIGIN], endpoint=ORIGIN, make_tables=True,
                           model_client_factory=self.refuse_client, **options).state.runtime
        if runtime.maintenance_capture is not None:
            runtime.maintenance_capture.maintenance.wall_clock = lambda: self.now
        runtime.start()
        self.addCleanup(runtime.stop)
        if runtime.maintenance_capture is not None:
            self.assertEqual(runtime.maintenance_capture.stop(timeout=15), {"stopped": True, "in_flight": False})
        return runtime

    def workers(self, runtime):
        with runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                "SELECT id,kind,active,revision FROM principals WHERE display_name=?", (PROGRAM + " worker",))]

    def routines(self, runtime):
        with runtime.database.read() as uow:
            return uow.connection.execute("SELECT COUNT(*) FROM routines").fetchone()[0]

    def test_a_fresh_installation_with_nothing_connected_makes_a_nightly_backup(self):
        self.export_stand_in()
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        self.assertEqual(self.try_once(runtime, generation)["state"], "complete")
        self.assertEqual(self.finished_job(runtime, generation)["state"], "succeeded")

    def test_there_is_one_worker_and_no_schedule_whatever_happens_next(self):
        first = self.serve()
        worker, = self.workers(first)
        self.assertEqual((worker["kind"], worker["active"], self.routines(first)), ("system", 1, 0))
        with first.database.transaction() as uow:          # what connecting an extension does
            first.authority.register_workers(uow)
        self.assertEqual(self.workers(first), [worker])
        first.stop()
        second = self.serve()
        self.assertEqual((self.workers(second), self.routines(second)), ([worker], 0))

    def test_an_older_installation_gets_the_worker_at_its_next_start(self):
        older = self.serve(nightly_maintenance=None)       # setup's own workers are there, this one is not
        self.assertEqual(self.workers(older), [])
        with older.database.read() as uow:
            before = uow.connection.execute("SELECT COUNT(*) FROM principals").fetchone()[0]
        older.stop()
        runtime = self.serve()
        self.assertEqual(len(self.workers(runtime)), 1)
        with runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM principals").fetchone()[0], before + 1)

    def test_a_worker_that_was_switched_off_stays_off(self):
        first = self.serve()
        with first.database.transaction() as uow:
            self.assertTrue(first.authority.retire_worker(PROGRAM, uow))
        worker, = self.workers(first)
        self.assertEqual(worker["active"], 0)
        first.stop()
        self.assertEqual(self.workers(self.serve()), [worker])
