"""Integration enqueue and cancellation on independent SQLite connections."""

import multiprocessing
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from engine_email.models import HistoryConfig, IntegrationClient, IntentSubmission, Mailbox, Settings
from engine_email.service import EmailService, IntentCancelled, IntentConflict
from engine_email.store import Store


CLIENT = IntegrationClient(client_id="paper", secret="i" * 40, workflow_owner="paper", allowed_mailboxes=["box"])
BOX = Mailbox(ref="box", folder_id="folder", address="sender@example.test", project_id="project")


def open_service(settings):
    return EmailService(settings, Store(settings.database), SimpleNamespace(account_id="fake"))


def exit_after_staging(settings, submission):
    service = open_service(settings)
    stage = service.store._history

    def interrupt(db, request_id, kind):
        stage(db, request_id, kind)
        if kind == "send.prepared" and db.execute("SELECT count(*) FROM history_outbox").fetchone()[0] == 1:
            os._exit(76)  # Skip context manager cleanup and SQLite close.

    with patch.object(service.store, "_history", interrupt):
        service.submit_intent(CLIENT, submission)


class QueueAtomicityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(65537, 2048).public_key()
        cls.public_key = key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        key = root / "history.pub"
        key.write_bytes(self.public_key)
        history = HistoryConfig(database=str(root / "history.db"), public_key_file=str(key), start_cursor="test")
        self.settings = Settings(database=root / "ledger.db", history=history, integrations=(CLIENT,),
            mailboxes=(BOX,), read_token="r" * 40, send_token="s" * 40, api_token="test")
        self.service = open_service(self.settings)
        self.deadline = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    def submission(self, body="Approved"):
        return IntentSubmission(intent_id="one", category="cold_outreach", expires_at=self.deadline,
            message=dict(request_id="ignored", project_id=BOX.project_id, mailbox=BOX.ref,
                from_address=BOX.address, to=["recipient@example.test"], subject="Test", body=body),
            correlation=dict(stop_key=dict(contact_key="recipient@example.test", project_id=BOX.project_id)))

    def counts(self):
        with self.service.store.connect() as db:
            return tuple(db.execute("""SELECT (SELECT count(*) FROM integration_intents),
                (SELECT count(*) FROM sends), (SELECT count(*) FROM history_outbox),
                (SELECT count(*) FROM integration_cancellations)""").fetchone())

    def assert_stable_winner(self, service, queued):
        self.assertEqual(service.submit_intent(CLIENT, self.submission()), queued)
        with self.assertRaises(IntentConflict):
            service.submit_intent(CLIENT, self.submission("Changed"))
        self.assertEqual(service.intent(CLIENT, "one"), queued)

    def assert_recoverable(self):
        self.assertEqual(self.counts(), (0, 0, 0, 0))
        service = open_service(self.settings)
        self.assertIsNone(service.intent(CLIENT, "one"))
        queued = service.submit_intent(CLIENT, self.submission())
        self.assertEqual(queued["state"], "queued")
        self.assertFalse(queued["transmission_began"])
        self.assert_stable_winner(service, queued)
        self.assertEqual(self.counts(), (1, 1, 1, 0))
        self.assertEqual([row["request_id"] for row in service.store.pending_sends()], [queued["request_id"]])
        service = open_service(self.settings)
        self.assert_stable_winner(service, queued)
        with service.history.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        cancelled = service.cancel_intent(CLIENT, "one")
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertFalse(cancelled["transmission_began"])
        self.assertEqual(open_service(self.settings).submit_intent(CLIENT, self.submission()), cancelled)
        self.assertEqual(service.store.pending_sends(), [])
        self.assertEqual(self.counts(), (1, 1, 0, 0))

    def interrupt_insert(self, table):
        with self.service.store.connect() as db:
            db.execute(f"CREATE TRIGGER interrupt BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
            self.service.submit_intent(CLIENT, self.submission())
        with self.service.store.connect() as db:
            db.execute("DROP TRIGGER interrupt")
        self.assert_recoverable()

    def test_send_insert_failure_rolls_back_intent(self):
        self.interrupt_insert("sends")

    def test_outbox_insert_failure_rolls_back_intent_and_send(self):
        self.interrupt_insert("history_outbox")

    def test_process_exit_after_outbox_insert_rolls_back_all_three_rows(self):
        child = multiprocessing.get_context("spawn").Process(target=exit_after_staging,
            args=(self.settings, self.submission()))
        child.start()
        self.addCleanup(child.close)
        child.join(20)
        if child.is_alive():
            child.kill()
            child.join()
            self.fail("Child did not reach history staging")
        self.assertEqual(child.exitcode, 76)
        self.assert_recoverable()

    def test_rows_are_invisible_to_another_connection_until_history_is_ready(self):
        other = open_service(self.settings)
        staged, release = Event(), Event()
        stage = self.service.store._history

        def pause(db, request_id, kind):
            stage(db, request_id, kind)
            staged.set()
            self.assertTrue(release.wait(5))

        with patch.object(self.service.store, "_history", pause), ThreadPoolExecutor(1) as pool:
            submit = pool.submit(self.service.submit_intent, CLIENT, self.submission())
            try:
                self.assertTrue(staged.wait(2))
                self.assertEqual(self.counts(), (0, 0, 0, 0))
                self.assertIsNone(other.intent(CLIENT, "one"))
            finally:
                release.set()
            self.assertEqual(submit.result(timeout=2), other.intent(CLIENT, "one"))
        self.assertEqual(self.counts(), (1, 1, 1, 0))

    def race(self, first, second):
        """Hold the first writer until an independent service tries to write."""
        other = open_service(self.settings)
        pending, waiting, release = Event(), Event(), Event()
        original, competing = self.service.store.connect, other.store.connect

        @contextmanager
        def hold_commit():
            with original() as db:
                yield db
                if db.in_transaction:
                    pending.set()
                    self.assertTrue(release.wait(5))

        @contextmanager
        def watch_writer():
            with competing() as db:
                db.set_trace_callback(lambda sql: waiting.set() if sql.startswith("BEGIN") else None)
                yield db

        with (patch.object(self.service.store, "connect", hold_commit),
              patch.object(other.store, "connect", watch_writer), ThreadPoolExecutor(2) as pool):
            winner = pool.submit(first, self.service)
            try:
                self.assertTrue(pending.wait(2))
                contender = pool.submit(second, other)
                self.assertTrue(waiting.wait(2))
            finally:
                release.set()
            return winner.result(timeout=2), contender

    def submit(self, service):
        return service.submit_intent(CLIENT, self.submission())

    def cancel(self, service):
        return service.cancel_intent(CLIENT, "one")

    def test_tombstone_blocks_a_competing_submit(self):
        tombstone, submission = self.race(self.cancel, self.submit)
        self.assertTrue(tombstone["tombstone"])
        with self.assertRaises(IntentCancelled):
            submission.result()
        reopened = open_service(self.settings)
        self.assertEqual(reopened.intent(CLIENT, "one"), tombstone)
        self.assertEqual(self.cancel(reopened), tombstone)
        with self.assertRaises(IntentCancelled):
            self.submit(reopened)
        self.assertEqual(self.counts(), (0, 0, 0, 1))

    def test_competing_cancel_finds_the_queued_send(self):
        queued, cancellation = self.race(self.submit, self.cancel)
        cancelled = cancellation.result()
        self.assertEqual(cancelled["request_id"], queued["request_id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertFalse(cancelled["transmission_began"])
        self.assertEqual(self.submit(open_service(self.settings)), cancelled)
        self.assertEqual(self.counts(), (1, 1, 0, 0))

    def test_competing_duplicate_returns_one_receipt(self):
        queued, duplicate = self.race(self.submit, self.submit)
        self.assertEqual(duplicate.result(), queued)
        self.assertEqual(self.counts(), (1, 1, 1, 0))
        self.assert_stable_winner(open_service(self.settings), queued)
        self.assertEqual(self.counts(), (1, 1, 0, 0))

    def test_competing_changed_content_is_an_intent_conflict(self):
        queued, conflict = self.race(self.submit, lambda svc: svc.submit_intent(CLIENT, self.submission("Changed")))
        with self.assertRaises(IntentConflict):
            conflict.result()
        self.assert_stable_winner(self.service, queued)
        self.assertEqual(self.counts(), (1, 1, 1, 0))
        self.assert_stable_winner(open_service(self.settings), queued)
        self.assertEqual(self.counts(), (1, 1, 0, 0))
