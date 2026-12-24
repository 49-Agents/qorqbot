"""The nudge pass scans the authoring tree outside its database write unit.

The scan walks and hashes the whole authoring tree and commits in the module store. It is a step of the pass that runs
before the host write unit is opened: no host writer is held while it runs, it runs once per pass even when the unit's
first write is refused and the unit runs again, and a scan that is busy or fails never stops the pass's database work.
"""
from contextlib import nullcontext
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS

from qorqut.agentic.inbox import attach_agentic_inbox
from qorqut.composition.assembly import host_assembly
from qorqut.native_chat.nudges import NudgeBackend, isolated
from qorqut.service.changes import ChangeFeed
from qorqut_agentic.errors import AgenticError
from qorqut_operations.storage.database import Database

BUSY_TIMEOUT = 0.5   # how long a unit that does need the writer waits for it here
HELD = 0.15          # how long another writer keeps it in the case that lets the unit through
INSTANCE = 'inst_' + '1' * 32


class RecordingChanges:
    """The module change feed with its scan recorded: it can be blocked, refused or made to fail."""

    def __init__(self):
        self.scans = 0
        self.timeouts = []
        self.block = None
        self.failure = None
        self.entered = threading.Event()

    def list(self, *, after, limit=100):
        return {'changes': [], 'after': after, 'next_after': after, 'head': 0, 'has_more': False}

    def scan(self, attribution=None, *, lock_timeout=30.0):
        self.scans += 1
        self.timeouts.append(lock_timeout)
        self.entered.set()
        if self.block is not None:
            self.block.wait(5)
        if self.failure is not None:
            raise self.failure
        return {'change': None, 'head': 0}


class FakeLayer:
    """An opened agentic layer whose only used part is the change feed."""

    instance_id = INSTANCE

    def __init__(self):
        self.changes = RecordingChanges()


class NudgeReconcileScanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'operations.sqlite3'
        self.db = Database(self.path, assembly=host_assembly(ChangeFeed()), busy_timeout=BUSY_TIMEOUT).initialize_target()
        self.addCleanup(self.db.close)
        self.raw_connection = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
        self.addCleanup(self.raw_connection.close)
        self.raw_connection.execute('CREATE TABLE reconcile_duty (part TEXT)')
        self.layer = FakeLayer()
        self.duty_runs = []
        self.runtime = NS(database=self.db, application=NS(ensure_writes_open=lambda _: None,
                                                          writer_admission=NS(writer=nullcontext)))
        self.nudges = NudgeBackend(self.runtime, None, None, None, None, None, reconcile=self.duty)
        self.runtime.inbox_nudges = self.nudges
        self.bridge = attach_agentic_inbox(self.runtime, self.layer, NS())
        # Whether the pass's duties record a row: a case where the unit's first write must come later turns it off.
        self.records = True

    def duty(self, uow):
        """One of the pass's database duties: it reads, then records a row, as the real duties do."""
        self.duty_runs.append(1)
        uow.connection.execute('SELECT count(*) FROM reconcile_duty').fetchone()
        if self.records:
            uow.connection.execute("INSERT INTO reconcile_duty VALUES('duty')")

    def rows(self):
        return [row[0] for row in self.raw_connection.execute('SELECT part FROM reconcile_duty ORDER BY part')]

    def binding(self):
        return self.raw_connection.execute('SELECT instance_id,last_sequence FROM agentic_inbox_cursor').fetchall()

    def hold_writer(self, release_after=None):
        """Another writer takes SQLite's write lock: for good, or for ``release_after`` seconds."""
        self.raw_connection.execute('BEGIN IMMEDIATE')
        release = lambda: self.raw_connection.in_transaction and self.raw_connection.execute('ROLLBACK')
        self.addCleanup(release)
        if release_after is not None:
            timer = threading.Timer(release_after, release)
            timer.start()
            self.addCleanup(timer.join)
        return release

    def test_scan_does_not_hold_the_writer(self):
        self.layer.changes.block = threading.Event()
        thread = threading.Thread(target=self.nudges._run_hook)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.layer.changes.block.set)
        self.assertTrue(self.layer.changes.entered.wait(5), 'the pass never reached the scan')
        # A second write unit of this process finishes while the scan is still blocked.
        with self.db.transaction() as uow:
            uow.connection.execute("INSERT INTO reconcile_duty VALUES('other')")
        self.layer.changes.block.set()
        thread.join(5)
        self.assertEqual(self.rows(), ['duty', 'other'])

    def test_scan_runs_once_per_pass_when_the_first_write_is_refused(self):
        self.hold_writer(HELD)
        self.nudges._run_hook()
        self.assertEqual((self.layer.changes.scans, self.layer.changes.timeouts), (1, [0]))
        self.assertEqual(len(self.duty_runs), 2)        # the refused attempt, then the unit that wrote
        self.assertEqual(self.rows(), ['duty'])         # its effect committed once, though the body ran twice
        self.assertEqual(self.binding(), [(INSTANCE, 0)])

    def test_scan_runs_once_per_pass_when_the_first_write_comes_after_it(self):
        # The duties record nothing here, so the unit's first write is the inbox drain's own: it is refused and the
        # whole body, the tree scan included, would run a second time.
        self.records = False
        self.hold_writer(HELD)
        self.nudges._run_hook()
        self.assertEqual(self.layer.changes.scans, 1)
        self.assertEqual(len(self.duty_runs), 2)        # the refused attempt, then the unit that wrote
        self.assertEqual(self.binding(), [(INSTANCE, 0)])

    def test_busy_scan_does_not_stop_the_database_duties(self):
        self.layer.changes.failure = AgenticError('could not acquire the authoring lock in time', code='lock_timeout')
        with self.assertLogs('qorqut.agentic.inbox', 'WARNING'):
            self.nudges._run_hook()
        self.assertEqual(len(self.duty_runs), 1)
        self.assertEqual(self.rows(), ['duty'])
        self.assertEqual(self.binding(), [(INSTANCE, 0)])
        self.assertEqual(self.bridge.last_callback_failure['code'], 'lock_timeout')

    def test_a_slow_pass_names_the_parts_that_made_it_slow(self):
        def slow(uow):
            isolated(uow, 'Fake slow duty', lambda: time.sleep(1.05))

        self.nudges.reconcile = slow
        with self.assertLogs('qorqut.native_chat.nudges', level='WARNING') as logs:
            self.nudges._run_hook()
        slow_lines = [line for line in logs.output if 'inbox_nudges.reconcile slow:' in line]
        self.assertEqual(len(slow_lines), 1, logs.output)
        self.assertIn('Fake slow duty:', slow_lines[0])
        self.assertRegex(slow_lines[0], r'runs=[12]\b')
        self.assertRegex(slow_lines[0], r'total_ms=\d{4,}')

    def test_a_fast_pass_logs_no_parts(self):
        with self.assertNoLogs('qorqut.native_chat.nudges', level='WARNING'):
            self.nudges._run_hook()

    def test_failed_scan_does_not_stop_the_database_duties_and_is_reported(self):
        self.layer.changes.failure = RuntimeError('the tree could not be read')
        with self.assertLogs('qorqut.agentic.inbox', 'WARNING') as logs:
            self.nudges._run_hook()
        self.assertEqual([record.getMessage() for record in logs.records],
                         ['Agentic inbox reconcile failed: agentic_callback_failed (RuntimeError)'])
        self.assertEqual(self.rows(), ['duty'])
        self.assertEqual(self.binding(), [(INSTANCE, 0)])
        failure = self.bridge.last_callback_failure
        self.assertEqual((failure['code'], failure['error_type']), ('agentic_callback_failed', 'RuntimeError'))


if __name__ == '__main__':
    unittest.main()