"""A file change that ended half done never stops the later backups for good, and never the start.

Real service composition and nightly backup of ``test_backup_window``. The errors are made up: the file is written, then the
file system or the database refuses."""
import contextlib
from dataclasses import replace
import errno
import json
import os
import sqlite3
import unittest
from unittest import mock

from qorqut.bootstrap.initialize import owner_context
from qorqut.storage import backup_notices
from qorqut_operations.application.engine import Application
from qorqut_operations.contracts import DomainError, InvocationOptions, PreparedChange, ResourceRef, new_id, plain
from qorqut_operations.document_history.text import EXTERNAL_AUTHOR
from qorqut_operations.signoffs import service as signoffs
from qorqut_operations.storage import quiescence, receipts
from qorqut_operations.storage.executor import PreparedFileExecutor

from test_backup_window import WindowCase

HALF = "An earlier change is only half finished, so no backup can be made."
RESTART = HALF + " Restart Qorqbot to clear this."
OUTSIDE = "Somebody else's text.\n"


class Case(WindowCase):
    def invoke(self, runtime, operation, arguments, revision=None):
        return runtime.application.invoke(owner_context(self.created["owner_principal_id"]), operation, arguments,
                                          InvocationOptions(idempotency_key=new_id(), expected_revision=revision))

    def ok(self, result):
        self.assertIn(result.status, ("ok", "signoff_required"), result.error)
        return plain(result.data)

    def fails(self, runtime, error):
        """Every change of a file ends with ``error`` after the file is written."""
        return mock.patch.object(runtime.application.file_executor.file_applier, "after_replace", side_effect=error)

    def query(self, statement, values=()):
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            return connection.execute(statement, values).fetchall()

    def claims(self):
        return self.query("SELECT COUNT(*) FROM resource_claims")[0][0]

    def receipt(self, operation="notes_create"):
        """State and saved error of the newest change of this kind."""
        (state, error), = self.query("SELECT state,error_json FROM apply_receipts WHERE operation_name=? "
                                     "ORDER BY created_at DESC,rowid DESC LIMIT 1", (operation,))
        return state, json.loads(error) if error else None

    def titles(self, runtime):
        return [item["metadata"]["title"] for item in self.ok(self.invoke(runtime, "notes_list", {}))["items"]]

    def note(self, runtime, title):
        """A finished note: its row and its file."""
        self.ok(self.invoke(runtime, "notes_create", {"title": title, "body": "First text.\n"}))
        return self.row(title)

    def row(self, title):
        (identity, path, revision), = self.query(
            "SELECT id,path,revision FROM documents WHERE json_extract(metadata_json,'$.title')=?", (title,))
        return identity, next(self.paths.operations.rglob(path.rsplit("/", 1)[-1])), revision

    def card(self, runtime):
        """The text of the card after one more backup that fails."""
        for shown in backup_notices.view(runtime)["notices"]:
            backup_notices.close(runtime, shown["id"])
        self.now += 60
        capture = self.try_once(runtime, self.request(runtime, self.routine(runtime, "Nightly " + new_id()[:8])))
        self.assertEqual(capture["state"], "failed", capture)
        runtime.maintenance_capture.poll_once()
        shown, = backup_notices.view(runtime)["notices"]
        return shown["text"]

    def restart(self, runtime):
        self.assertTrue(runtime.stop().clean)
        self.now += 60
        return self.serve()


class DirectChange(Case):
    def test_the_next_start_finishes_it_once(self):
        runtime = self.serve()
        for title, error in (("From the file system", OSError(errno.EIO, os.strerror(errno.EIO))),
                             ("From the database", DomainError("storage_error", "Operational storage failed"))):
            with self.fails(runtime, error):
                self.assertEqual(self.invoke(runtime, "notes_create", {"title": title, "body": "Synthetic"}).status, "error")
            state, saved = self.receipt()
            self.assertEqual((state, saved["retryable"]), ("failed", False), saved)       # as older versions saved it too
        self.assertGreater(self.claims(), 0)
        self.assertIn(RESTART, self.card(runtime))
        for _ in range(2):                                          # the second start has nothing left to finish
            runtime = self.restart(runtime)
            titles = self.titles(runtime)
            self.assertEqual([titles.count("From the file system"), titles.count("From the database"), self.claims()], [1, 1, 0])
        self.assert_usable(runtime)

    def test_an_error_that_stays_is_met_once_per_start(self):
        runtime = self.serve()
        with self.fails(runtime, DomainError("storage_error", "Operational storage failed")):
            self.invoke(runtime, "notes_create", {"title": "Half done", "body": "Synthetic"})
        held = self.claims()
        for error in (DomainError("storage_error", "Operational storage failed"), RuntimeError("synthetic")):
            with self.subTest(repr(error)):
                tried = mock.Mock(side_effect=error)
                with mock.patch.object(signoffs, "FILE_RECOVERY_INTERVAL", 0.05), mock.patch.object(PreparedFileExecutor, "resume", tried):
                    runtime = self.restart(runtime)
                    self.assertIsNone(self.refused(runtime))        # it has started, and works
                    for _ in range(3):                              # passes of the running worker
                        runtime.signoffs._recover_pending_files()
                self.assertEqual((tried.call_count, self.claims()), (1, held))
                self.assertEqual(self.receipt()[0], "failed")
        runtime = self.restart(runtime)
        self.assertEqual((self.titles(runtime).count("Half done"), self.claims()), (1, 0))

    def test_a_file_with_other_content_is_kept_and_the_change_given_up(self):
        runtime = self.serve()
        identity, old, revision = self.note(runtime, "Saved before")
        error = DomainError("storage_error", "Operational storage failed")
        with self.fails(runtime, error):
            self.invoke(runtime, "notes_update", {"document_id": identity, "body": "Second text.\n"}, revision)
            self.invoke(runtime, "notes_create", {"title": "Never recorded", "body": "Synthetic"})
        new = next(path for path in old.parent.glob("*never-recorded*"))
        old.write_text(OUTSIDE)
        new.write_text(OUTSIDE)
        with self.assertLogs("qorqut_operations.storage.executor", "WARNING") as logged:
            runtime = self.restart(runtime)
        self.assertEqual(len([line for line in logged.output if "is given up" in line]), 2, logged.output)
        self.assertNotIn("Somebody", "".join(logged.output))
        self.assertEqual((old.read_text(), new.read_text(), self.claims()), (OUTSIDE, OUTSIDE, 0))
        for operation in ("notes_update", "notes_create"):
            state, saved = self.receipt(operation)
            self.assertEqual((state, saved["details"]["outcome"]), ("conflicted", "not done"))
        # The new note has no record, so only the older one still differs from what Qorqbot saved.
        self.assertIn('because the document "Saved before" differs from', self.card(runtime))
        self.save(runtime, identity)
        self.assert_usable(runtime)

    def test_a_lasting_refusal_gives_it_up(self):
        runtime = self.serve()
        with self.fails(runtime, DomainError("storage_error", "Operational storage failed")):
            self.invoke(runtime, "notes_create", {"title": "Half done", "body": "Synthetic"})
        with mock.patch.object(PreparedFileExecutor, "resume", side_effect=DomainError("forbidden", "synthetic")):
            runtime = self.restart(runtime)
        state, saved = self.receipt()
        self.assertEqual((state, saved["code"], saved["details"]["outcome"], self.claims()), ("failed", "forbidden", "not done", 0))
        self.assert_usable(runtime)

    def save(self, runtime, identity):
        """As the note page does it: it shows the text of the file, and saves a small change of exactly that text."""
        shown = self.ok(self.invoke(runtime, "notes_get", {"document_id": identity}))
        shown = shown.get("note") or shown.get("document") or shown
        self.assertEqual(shown["body"].strip(), OUTSIDE.strip())
        self.ok(self.invoke(runtime, "notes_update", {"document_id": identity, "body": shown["body"] + "Checked.\n",
                                                      "expected_content_hash": shown["content_hash"]}, shown["revision"]))
        kept = self.query("SELECT COUNT(*) FROM qdv_document_versions WHERE document_id=? AND author_id=? AND content LIKE ?",
                          (identity, EXTERNAL_AUTHOR, "%" + OUTSIDE.strip() + "%"))
        self.assertEqual(kept, [(1,)])                              # nothing of the outside text is lost

    def test_documents_edited_outside_are_named_until_they_are_saved(self):
        runtime = self.serve()
        notes = [self.note(runtime, title) for title in ("First note", "Second note")]
        for _, path, _ in notes:
            path.write_text(OUTSIDE)
        self.assertRegex(self.card(runtime), 'No backup can be made, because the document "(First|Second) note" and 1 more differ')
        self.save(runtime, notes[0][0])
        text = self.card(runtime)
        self.assertIn('No backup can be made, because the document "Second note" differs from the version that Qorqbot saved. Open it '
                      "in Qorqbot, check it, make a small change and save it. Then the next backup can be made.", text)
        self.assertNotIn(notes[1][1].name, text)
        self.save(runtime, notes[1][0])
        self.assert_usable(runtime)


class ApprovedChange(Case):
    def setUp(self):
        super().setUp()
        real = Application._decisions

        def ask(application, context, descriptor, *arguments, **options):
            found = real(application, context, descriptor, *arguments, **options)
            return {name: replace(decision, mode="signoff") for name, decision in found.items()} \
                if descriptor.name in ("notes_create", "context_upload") else found
        patch = mock.patch.object(Application, "_decisions", ask)
        patch.start()
        self.addCleanup(patch.stop)

    def half_done(self, runtime, operation="notes_create"):
        """The owner approves a new note or upload; its file is written and then the database refuses."""
        with self.fails(runtime, DomainError("storage_error", "Operational storage failed")):
            staged = self.invoke(runtime, operation, {"title": "Approved note", "body": "Synthetic"})
            self.assertEqual(staged.status, "signoff_required", staged.error)
            identity = staged.signoff["id"]
            (revision, digest, status), = self.query(
                "SELECT proposal_revision,payload_hash,status_revision FROM signoffs WHERE id=?", (identity,))
            result = runtime.signoffs.review(owner_context(self.created["owner_principal_id"]), identity, decision="approve",
                proposal_revision=revision, payload_hash=digest, expected_status_revision=status, idempotency_key=new_id())
            self.assertIn(result.status, ("ok", "accepted"), result.error)
            self.wait("the failure", lambda: self.state(identity) == "failed")
        self.assertGreater(self.claims(), 0)
        return identity

    def state(self, identity):
        return self.query("SELECT state FROM signoffs WHERE id=?", (identity,))[0][0]

    def test_the_next_start_finishes_what_the_owner_approved(self):
        runtime = self.serve()
        identity = self.half_done(runtime)
        self.assertIn(RESTART, self.card(runtime))
        with self.assertLogs("qorqut_operations.signoffs.service", "INFO") as logged:
            runtime = self.restart(runtime)
        self.assertEqual([identity in line for line in logged.output], [True], logged.output)
        self.wait("the change", lambda: self.state(identity) == "applied")
        self.assertEqual((self.titles(runtime).count("Approved note"), self.claims()), (1, 0))
        self.assert_usable(runtime)

    def test_one_that_can_never_be_finished_is_given_up(self):
        runtime = self.serve()
        identity = self.half_done(runtime)
        written = next(self.paths.operations.rglob("*approved-note*.md"))
        written.write_text(OUTSIDE)
        runtime = self.restart(runtime)
        self.assertEqual((written.read_text(), self.state(identity), self.claims()), (OUTSIDE, "failed", 0))
        self.assertEqual(self.receipt()[1]["details"]["outcome"], "not done")
        self.assert_usable(runtime)

    def test_one_with_an_effect_outside_is_not_touched(self):
        runtime = self.serve()
        identity = self.half_done(runtime)
        held = self.claims()
        with mock.patch.object(signoffs, "stays_inside", return_value=False), \
                mock.patch.object(quiescence, "stays_inside", return_value=False):
            runtime = self.restart(runtime)
            self.assertEqual((self.state(identity), self.claims()), ("failed", held))
            text = self.card(runtime)
        self.assertIn(HALF, text)
        self.assertNotIn("Restart", text)

    def test_an_upload_is_finished_with_its_one_job_and_no_other_job_is(self):
        runtime = self.serve()
        identity = self.half_done(runtime, "context_upload")
        held = self.claims()
        jobs = "SELECT kind FROM jobs WHERE kind LIKE 'context.%'"
        with mock.patch.object(receipts, "FINISHED_WITH_JOB", frozenset({"context.instruct"})):     # the upload has another job
            runtime = self.restart(runtime)
            self.assertEqual((self.state(identity), self.claims(), self.query(jobs)), ("failed", held, []))
            self.assertNotIn("Restart", self.card(runtime))
        self.assertIn(RESTART, self.card(runtime))
        for _ in range(2):                                          # the second start queues nothing more
            runtime = self.restart(runtime)
            self.wait("the upload", lambda: self.state(identity) == "applied")
            self.assertEqual((self.claims(), self.query(jobs)), (0, [("context.file",)]))
        self.assert_usable(runtime)

    def test_only_one_new_job_of_the_allowed_kind_may_be_in_the_change(self):
        def plan(*kinds, action="insert"):
            jobs = [PreparedChange("record", ResourceRef("jobs", new_id()), action, {} if kind is None else {"kind": kind})
                    for kind in kinds]
            return mock.Mock(changes=[PreparedChange("record", ResourceRef("documents", new_id()), "insert", {}), *jobs])
        self.assertTrue(receipts.stays_inside(plan()))
        self.assertTrue(receipts.stays_inside(plan("context.file")))
        for refused in (plan("context.file", "context.file"), plan("context.file", "platform.dispatch"), plan("unknown"),
                        plan(None), plan("context.file", action="update")):
            self.assertFalse(receipts.stays_inside(refused))


if __name__ == "__main__":
    unittest.main()
