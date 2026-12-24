"""The Context queue driver's mechanical reconcile: one write unit per step, and one per receipt it verifies.

Real store, real filings with their prepared jobs and real completion receipts, and the real driver. No Context, Git, model
or provider work runs here: the pass is about storage, so every write unit it opens is recorded and a second connection asks
SQLite whether the writer is free at the moments that matter.
"""
from contextlib import contextmanager
import json
import sqlite3
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

from qorqut_context import Context, Pipeline
from qorqut_context.integration.driver import ContextQueueDriver
from qorqut_context.integration.filing import FilingOutcomes, envelope
from qorqut_context.integration.queue.queue import encode
from qorqut_operations.contracts import new_id, utc_now
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.repositories import UNSET
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed

MISSING, STOPPED, VERIFY = ("context_queue_driver_reconcile.missing", "context_queue_driver_reconcile.stopped",
                            "context_queue_driver_reconcile.verify")
WAIT = 20  # seconds a helper thread may take before the test gives up on it; never slept in full
BODY = "A filed source body.\n"
CURRENT = {"version": 1, "digest": "c" * 64}   # the document program as it is registered now
CHANGED = "b" * 64                             # a definition digest no registered program has any more


class RecordingDatabase(Database):
    """A store that records every write unit it opens and runs a hook once each of them has closed.

    The hook runs on the caller's thread after the unit committed or rolled back, which is exactly the moment between two
    units of one pass: whatever else wants the writer can be let in there.
    """

    def __init__(self, *arguments, **keywords):
        super().__init__(*arguments, **keywords)
        self.opened = []
        self.after_unit = None

    @contextmanager
    def transaction(self, *, project_id=UNSET, operation=None):
        self.opened.append(operation)
        try:
            with super().transaction(project_id=project_id, operation=operation) as uow:
                yield uow
        finally:
            if self.after_unit is not None:
                self.after_unit(operation)


class Programs:
    """The registered program catalog the driver checks a receipt against: one definition per kind, or none."""

    def __init__(self):
        self.definitions = {"context.file": CURRENT}
        self.on_lookup = None

    def get(self, kind):
        if self.on_lookup is not None:
            self.on_lookup(kind)
        return self.definitions.get(kind)


class ReconcileCase(unittest.TestCase):
    """One store holding filings with their prepared jobs and queue inputs, and the driver that reconciles them."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.db = RecordingDatabase(self.root / "state.sqlite", assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.worker, self.driver_id = new_id(), new_id(), new_id()
        now = utc_now()
        with self.db.transaction() as uow:
            uow.connection.executemany("INSERT INTO principals(id,kind,display_name,created_at,updated_at) VALUES (?,?,?,?,?)",
                                       [(self.owner, "human", "Owner", now, now),
                                        (self.worker, "system", "Filing worker", now, now),
                                        (self.driver_id, "system", "Context queue driver", now, now)])
        self.context, self.events = Context.initialize(self.root / "context", self.root / "runtime"), 0
        self.programs = Programs()
        self.driver = ContextQueueDriver(self.db, self.context, Pipeline(self.context), driver_id=self.driver_id,
                                         outcomes=FilingOutcomes(), programs=self.programs, coordinator=lambda uow: None)

    # -- the stored rows ---------------------------------------------------------------------------------------------

    def filed(self, *, published=False, definition=CURRENT["digest"]):
        """One accepted source version with its filing, its prepared job and its queue input, as the adapter admits them."""
        self.events += 1
        source_id, version_id, filing_id, job_id, input_id = new_id(), new_id(), new_id(), new_id(), new_id()
        path, at = "foundation/documents/" + source_id + ".txt", utc_now()
        event_id = None if not published else "e%04d" % self.events
        result = None if not published else json.dumps({"published_commit": "commit-%04d" % self.events})
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO jobs(id,project_id,target_namespace,kind,principal_id,initiated_by_principal_id,arguments_json,"
                "definition_ref_json,dedupe_key,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, None, "global", "context.file", self.worker, None, json.dumps({"filing_id": filing_id}),
                 json.dumps({"version": 1, "digest": definition}), "filing:" + filing_id, "queued", at, at))
            uow.connection.execute(
                "INSERT INTO context_source_versions(id,project_id,source_kind,source_id,source_revision,operation,source_path,"
                "source_digest,retracts_revision,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (version_id, None, "document", source_id, 1, "add", path, envelope.fingerprint(BODY), None, self.owner, at))
            uow.connection.execute(
                "INSERT INTO context_filings(id,project_id,source_version_id,request_id,job_id,program_id,program_version,"
                "definition_digest,worker_id,initiated_by,input_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (filing_id, None, version_id, "request-" + filing_id, job_id, "context.file", 1, definition, self.worker, None,
                 input_id, at))
            uow.connection.execute(
                "INSERT INTO context_inputs(id,project_id,input_kind,operation,payload_json,submitted_by,created_at,state,"
                "context_event_id,result_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (input_id, None, "general", "add", encode({"operation": "add", "path": path, "content": BODY,
                                                          "metadata": {"kind": "note"}, "submitted_by": self.owner}), self.owner,
                 at, "published" if published else "queued", event_id, result))
        return NS(input_id=input_id, filing_id=filing_id, job_id=job_id, path=path)

    def receipt(self, record):
        """The terminal outcome receipt of a final filing, recorded as the queue's own outcome step records it."""
        with self.db.transaction() as uow:
            return FilingOutcomes().record(uow, uow.connection.execute("SELECT * FROM context_inputs WHERE id=?",
                                                                      (record.input_id,)).fetchone())

    def job_state(self, record, state):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE jobs SET state=? WHERE id=?", (state, record.job_id))

    def receipt_state(self, receipt, state, code=None):
        """Leave a receipt in the application state a host's own apply step gave it."""
        with self.db.transaction() as uow:
            uow.connection.execute(
                "UPDATE context_completions SET state=?,application_json=?,resolved_at=?,revision=revision+1 WHERE id=?",
                (state, None if code is None else json.dumps({"code": code, "message": "The host decided."}),
                 utc_now() if state == "applied" else None, receipt["id"]))

    def stored(self, receipt):
        """The application state of a receipt and the code of its detail."""
        with self.db.read() as uow:
            row = uow.connection.execute("SELECT state, application_json FROM context_completions WHERE id=?",
                                         (receipt["id"],)).fetchone()
        return row["state"], None if row["application_json"] is None else json.loads(row["application_json"])["code"]

    def receipt_of(self, record):
        with self.db.read() as uow:
            row = uow.connection.execute("SELECT * FROM context_completions WHERE input_id=?", (record.input_id,)).fetchone()
        return None if row is None else dict(row)

    def input_state(self, record):
        with self.db.read() as uow:
            return uow.connection.execute("SELECT state FROM context_inputs WHERE id=?", (record.input_id,)).fetchone()["state"]

    def writer_is_free(self):
        """Whether another connection could take the writer right now, asked through SQLite's own lock."""
        probe = sqlite3.connect(self.db.path, timeout=0.0, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False
        probe.execute("ROLLBACK")
        return True

    # -- the cases ---------------------------------------------------------------------------------------------------

    def test_a_pass_opens_one_write_unit_per_step_and_one_per_pending_receipt(self):
        for _ in range(3):
            self.receipt(self.filed(published=True))
        self.db.opened.clear()
        self.assertEqual({"recorded": 0, "discarded_for_cancelled_job": 0, "conflicts": 0}, self.driver.reconcile())
        self.assertEqual([MISSING, STOPPED, VERIFY, VERIFY, VERIFY], self.db.opened)

    def test_a_receipt_holds_the_writer_and_the_next_one_gets_it_between_receipts(self):
        for _ in range(2):
            self.receipt(self.filed(published=True))
        inside, written, held, between = threading.Event(), threading.Event(), [], []

        def other_writer():
            self.assertTrue(inside.wait(WAIT))
            with self.db.transaction(operation="test_other_writer"):
                pass
            written.set()

        thread = threading.Thread(target=other_writer, daemon=True)
        self.addCleanup(thread.join, WAIT)
        thread.start()

        def lookup(kind):
            if not inside.is_set():
                inside.set()
                held.append(self.writer_is_free())      # this receipt's own unit holds the writer

        def after(operation):
            if operation == VERIFY and not written.is_set():
                self.assertTrue(written.wait(WAIT), "the next receipt opened before another writer could go")
                between.append(operation)

        self.programs.on_lookup, self.db.after_unit = lookup, after
        self.driver.reconcile()
        self.assertEqual([False], held, "a receipt's unit must hold the writer")
        self.assertEqual([VERIFY], between, "the writer must be free between two receipts")
        self.assertTrue(written.is_set())

    def test_a_pass_leaves_the_rows_the_one_unit_it_replaced_left(self):
        missing = self.filed(published=True)                       # a final bound input with no receipt
        stopped = self.filed()                                     # the unfinished input of a cancelled job
        self.job_state(stopped, "cancelled")
        cancelled = self.filed(published=True)
        cancelled_receipt = self.receipt(cancelled)
        self.job_state(cancelled, "cancelled")
        changed = self.filed(published=True, definition=CHANGED)    # its frozen definition is not the registered one
        changed_receipt = self.receipt(changed)
        self.job_state(changed, "running")
        recovered = self.filed(published=True)                      # a conflict its registered program clears again
        recovered_receipt = self.receipt(recovered)
        self.job_state(recovered, "running")
        self.receipt_state(recovered_receipt, "conflict", "binding_changed")
        applied = self.filed(published=True)
        applied_receipt = self.receipt(applied)
        self.job_state(applied, "running")
        self.receipt_state(applied_receipt, "applied", "applied")
        self.assertEqual({"recorded": 1, "discarded_for_cancelled_job": 1, "conflicts": 4}, self.driver.reconcile())
        self.assertEqual(("pending", None), self.stored(self.receipt_of(missing)))
        self.assertEqual("discarded", self.input_state(stopped))
        self.assertEqual(("conflict", "job_cancelled"), self.stored(self.receipt_of(stopped)))
        self.assertEqual(("conflict", "job_cancelled"), self.stored(cancelled_receipt))
        self.assertEqual(("conflict", "binding_changed"), self.stored(changed_receipt))
        self.assertEqual(("pending", None), self.stored(recovered_receipt))
        self.assertEqual(("applied", "applied"), self.stored(applied_receipt))

    def test_a_receipt_whose_lookup_raises_keeps_the_earlier_receipts_and_ends_that_pass(self):
        receipts = [self.receipt(self.filed(published=True)) for _ in range(3)]
        self.programs.definitions, lookups = {}, []

        def lookup(kind):
            lookups.append(kind)
            if len(lookups) == 2:
                raise OSError("The registered program definition could not be read")

        self.programs.on_lookup = lookup
        with self.assertRaises(OSError):
            self.driver.reconcile()
        self.assertEqual(2, len(lookups), "the failure still ends the pass, as it always did")
        self.assertEqual(["conflict", "pending", "pending"], sorted(self.stored(receipt)[0] for receipt in receipts))
        # The receipts after it are not lost: the next pass finishes them.
        self.programs.on_lookup = None
        self.driver.reconcile()
        self.assertEqual(["conflict"] * 3, [self.stored(receipt)[0] for receipt in receipts])


if __name__ == "__main__":
    unittest.main()