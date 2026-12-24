"""Reply-stop decisions with a real queue, offline drafts and disposable history."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from engine_email.fastmail import ProviderError
from engine_email.models import HandoffRequest, HistoryConfig, IntentSubmission, Mailbox, Outgoing, Settings
from engine_email.service import EmailService
from engine_email.store import Store
from test_queue_expiry import BOX, CLIENT, DraftProvider, RECIPIENT, SENDER


OTHER_BOX = Mailbox(ref="other", folder_id="other", address="other@example.test", project_id=BOX.project_id)
OTHER_PROJECT = Mailbox(ref="new", folder_id="new", address="new@example.test", project_id="new")
OTHER_CONTACT = "other-contact@example.test"
REPLY = {"id": "reply", "references": ["invalid", "draft@example.test", "<draft@example.test>"]}


class QueueReplyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(65537, 2048).public_key()
        cls.public_key = key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        key = root / "history.pub"
        key.write_bytes(self.public_key)
        history = HistoryConfig(database=str(root / "history.db"), public_key_file=str(key), start_cursor="test")
        self.client = CLIENT.model_copy(update={"handoff_destinations": ["human"]})
        self.settings = Settings(database=root / "store.db", history=history, integrations=(self.client,),
            mailboxes=(BOX, OTHER_BOX, OTHER_PROJECT), shared_senders=(SENDER,),
            read_token="r" * 40, send_token="s" * 40, api_token="test")
        self.deadline = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.provider = DraftProvider(lambda name: None)
        self.open_service()

    def open_service(self):
        self.store = Store(self.settings.database)
        self.service = EmailService(self.settings, self.store, self.provider)

    def reopen(self):
        self.service.close()
        self.open_service()

    def enqueue(self, identity, contact=RECIPIENT):
        return self.service.submit_intent(self.client, IntentSubmission(intent_id=identity,
            category="cold_outreach", expires_at=self.deadline,
            message=dict(project_id=BOX.project_id, mailbox=BOX.ref, from_address=SENDER.address,
                sender_ref=SENDER.ref, to=[contact], subject="Test", body="Approved"),
            correlation=dict(stop_key=dict(contact_key=contact, project_id=BOX.project_id))))

    def legacy(self, identity, box=BOX, contact=RECIPIENT, category="cold_outreach"):
        label = dict(workflow_owner="legacy", stop_key=dict(contact_key=contact, project_id=box.project_id))
        return Outgoing(request_id=identity, project_id=box.project_id, mailbox=box.ref,
            from_address=box.address, to=[contact], subject="Test", body="Approved", category=category,
            **(label if category == "cold_outreach" else {}))

    def sync(self, *items, box=BOX):
        self.store.sync_page(box.ref, box.folder_id, items, "page", complete=True)
        self.store.correlate_replies(box.ref, box.project_id)

    def stops(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM integration_stops")]

    def original_pending(self):
        receipt = self.enqueue("original")
        submit = self.provider.send_draft

        def pending(*args):
            return {**submit(*args), "undoStatus": "pending"}

        with patch.object(self.provider, "send_draft", pending):
            self.service.reconcile_pending()
        self.assertEqual(self.store.send(receipt["request_id"])["state"], "accepted")
        self.assertEqual(self.provider.recipients, [[RECIPIENT]])
        return receipt["request_id"]

    def assert_match(self, cursor, request_id, *, owner="owner", intent_id="original"):
        page = self.store.messages(BOX.ref, after=cursor, correlated_owner=owner, exclude_sent_copies=True)
        self.assertEqual(len(page["items"]), 1)
        reply = page["items"][0]
        self.assertEqual(reply["message"]["id"], "reply")
        self.assertEqual(reply["revision"], cursor + 1)
        self.assertEqual(reply["correlation"], dict(workflow_owner=owner, intent_id=intent_id,
            request_id=request_id, sent_request_id=request_id, matched_internet_message_id="<draft@example.test>"))
        first, = self.stops()
        self.assertEqual(first, dict(contact_key=RECIPIENT, project_id=BOX.project_id,
            workflow_owner=owner, reason="reply_detected", source_kind="reply", source_id="reply",
            created_at=first["created_at"]))
        self.store.correlate_replies(BOX.ref, BOX.project_id)
        self.reopen()
        self.assertEqual(self.store.messages(BOX.ref, after=page["cursor"])["items"], [])
        self.assertEqual(self.stops(), [first])
        return page["cursor"]

    def test_confirmation_matches_past_cursor_without_sync_then_preserves_handoff(self):
        request = self.original_pending()
        self.sync(REPLY)
        before = self.store.messages(BOX.ref, correlated_owner="owner")
        self.assertEqual(before, {"items": [], "cursor": 1})
        self.assertEqual(self.stops(), [])
        self.reopen()
        self.provider.confirmed = True
        self.service.reconcile_pending()
        self.assertEqual(self.service.intent(self.client, "original")["state"], "confirmed")
        cursor = self.assert_match(before["cursor"], request)
        first = self.stops()
        transfer = HandoffRequest(idempotency_key="transfer", workflow_owner="human")
        self.service.handoff(self.client, "reply", transfer)
        moved = self.store.messages(BOX.ref, after=cursor, correlated_owner="human")
        self.assertEqual(moved["cursor"], cursor + 1)
        self.assertEqual(moved["items"][0]["correlation"]["intent_id"], "original")
        self.sync({"id": "reply", "labels": ["flag"]})
        self.reopen()
        self.assertEqual(self.store.messages(BOX.ref, correlated_owner="owner")["items"], [])
        replay = self.store.messages(BOX.ref, after=moved["cursor"], correlated_owner="human")
        self.assertEqual(replay["cursor"], cursor + 2)
        self.assertEqual(replay["items"][0]["correlation"], moved["items"][0]["correlation"])
        self.assertEqual(self.stops(), first)
        calls = self.provider.calls.copy()
        self.enqueue("next")
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("next")["state"], "cancelled")
        self.assertEqual(self.service.submit(self.legacy("direct"))["result"]["reason"], "stop_guard")
        self.assertEqual(self.provider.calls, calls)
        self.assertEqual(self.provider.recipients, [[RECIPIENT]])
        self.assertEqual(self.store.shared_quota()["used"], 1)

    def test_legacy_draft_id_fallback_after_label_replay_stops_envelope(self):
        original = self.legacy("prior")
        self.store.begin_send(original)
        self.store.save_send("prior", "accepted", draft_internet_message_id="draft@example.test")
        self.sync({"id": "reply", "inReplyTo": ["<draft@example.test>"]})
        self.sync({"id": "reply", "labels": ["flag"]})
        cursor = self.store.messages(BOX.ref)["cursor"]
        self.assertEqual(cursor, 2)
        self.assertEqual(self.stops(), [])
        self.store.save_send("prior", "sent", result={"internet_message_id": None})
        self.assert_match(cursor, "prior", owner="legacy", intent_id=None)
        self.enqueue("next")
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("next")["result"], dict(intent_id="next", workflow_owner="owner",
            reason="stop_guard", not_sent=True))
        self.assertEqual(self.provider.calls, [])

    def test_reopen_repairs_historical_miss_before_queued_work(self):
        request = self.enqueue("original")["request_id"]
        self.service.reconcile_pending()
        # Pre-fix ledger after the cache cursor passed the unowned reply.
        self.store.sync_page(BOX.ref, BOX.folder_id, [REPLY], "page", complete=True)
        with self.store.write_transaction() as db:
            db.execute("INSERT INTO message_correlations VALUES(?, 'reply', 0, NULL, NULL, NULL, NULL, ?)",
                (BOX.ref, self.deadline))
            db.execute("INSERT OR REPLACE INTO correlation_cursor VALUES(?, 1)", (BOX.ref,))
        self.enqueue("next")
        calls = self.provider.calls.copy()
        self.reopen()
        self.assert_match(1, request)
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("next")["state"], "cancelled")
        self.assertEqual(self.provider.calls, calls)

    def test_stop_and_confirmation_commit_together(self):
        request = self.original_pending()
        self.sync(REPLY)
        self.provider.confirmed = True
        with self.store.connect() as db:
            db.execute("CREATE TRIGGER interrupt BEFORE INSERT ON integration_stops "
                "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
            self.service.reconcile_pending()
        self.assertEqual(self.store.send(request)["state"], "accepted")
        self.assertEqual(self.store.shared_quota()["reserved"], 1)
        self.assertEqual(self.store.messages(BOX.ref, after=1)["items"], [])
        self.assertEqual(self.stops(), [])
        with self.store.connect() as db:
            db.execute("DROP TRIGGER interrupt")
        self.reopen()
        self.service.reconcile_pending()
        self.assert_match(1, request)
        self.assertEqual(self.provider.recipients, [[RECIPIENT]])
        self.assertEqual(self.store.shared_quota()["reserved"], 0)

    def test_matching_ignores_sent_copies_removed_unrelated_and_other_mailboxes(self):
        self.original_pending()
        self.sync({**REPLY, "requestId": "engine-copy"}, {"id": "miss", "references": ["other@example.test"]},
            {**REPLY, "id": "removed"})
        self.sync({"id": "removed", "@removed": {}})
        self.sync(REPLY, box=OTHER_BOX)
        self.sync(REPLY, box=OTHER_PROJECT)
        self.provider.confirmed = True
        self.service.reconcile_pending()
        self.reopen()
        self.assertEqual(self.stops(), [])
        for box in (BOX, OTHER_BOX, OTHER_PROJECT):
            self.assertEqual(self.store.messages(box.ref, correlated_owner="owner")["items"], [])
        page = self.store.messages(BOX.ref, exclude_sent_copies=True)
        self.assertEqual([row["message"]["id"] for row in page["items"]], ["miss", "removed"])
        self.sync({**REPLY, "id": "real"})
        first, = self.stops()
        self.assertEqual(first["source_id"], "real")
        self.sync({**REPLY, "id": "later"})
        self.assertEqual(self.stops(), [first])

    def test_contact_and_project_scope_crosses_owners_and_preserves_conversations(self):
        self.service.submit(self.legacy("original"))
        self.sync(REPLY)
        self.assertEqual(self.service.submit(self.legacy("same-project", box=OTHER_BOX))["state"], "canceled")
        self.enqueue("other", OTHER_CONTACT)
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("other", OTHER_CONTACT)["state"], "confirmed")
        self.assertEqual(self.service.submit(self.legacy("new", box=OTHER_PROJECT))["state"], "sent")
        for category in ("conversational", None):
            message = self.legacy("chat-" + str(category), category=category)
            self.assertEqual(self.service.submit(message)["state"], "sent")
        self.assertEqual(self.provider.recipients, [[RECIPIENT], [OTHER_CONTACT]] + [[RECIPIENT]] * 3)

    def test_recovered_draft_with_stop_never_reenters_preparation(self):
        request = self.enqueue("follow")["request_id"]
        with patch.object(self.service, "prepare_and_send", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.service.reconcile_pending()
        self.assertEqual(self.store.send(request)["state"], "draft")
        self.store.record_stop("other", RECIPIENT, BOX.project_id, reason="reply_detected", source_kind="reply")
        self.reopen()
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("follow")["state"], "cancelled")
        self.assertEqual(self.store.shared_quota()["used"], 0)
        self.assertEqual(self.provider.calls, ["create"])

    def test_legacy_stop_during_verification_cancels_before_submission(self):
        def stop(name):
            if name == "list":
                self.store.record_stop("other", RECIPIENT, BOX.project_id, reason="reply_detected", source_kind="reply")

        self.provider.after_call = stop
        message = self.legacy("follow")
        receipt = self.service.submit(message)
        self.assertEqual(receipt["state"], "canceled")
        self.assertEqual(receipt["result"], {"reason": "stop_guard", "not_sent": True, "workflow_owner": "legacy"})
        self.reopen()
        self.assertEqual(self.service.submit(message), receipt)
        self.assertEqual(self.provider.recipients, [])

    def race(self, stage, state, *, lost=False):
        self.enqueue("original")
        self.service.reconcile_pending()
        follow = self.enqueue("follow")["request_id"]
        entered, release = Event(), Event()
        submitted = stage == "send"
        flush = self.store.flush_history

        def pause(name):
            if name == stage and not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(10))
                if lost:
                    raise ProviderError("offline", uncertain=True)

        def flush_history():
            flush()
            if self.store.send(follow)["state"] == "sending":
                pause("flush")

        self.provider.after_call = pause
        self.service.outlook_provider = self.provider
        with patch.object(self.store, "flush_history", flush_history), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.service.reconcile_pending)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.store.send(follow)["state"], state)
                self.assertEqual(self.provider.recipients, [[RECIPIENT]] * (2 if submitted else 1))
                self.sync(REPLY)
                self.assertTrue(self.store.stop_exists(RECIPIENT, BOX.project_id))
                visible = self.service.intent(self.client, "follow")
                self.assertEqual(visible["state"], "queued" if state == "queued" else "sending")
                self.assertEqual(self.enqueue("follow"), visible)
                self.assertEqual(self.enqueue("later")["state"], "queued")
            finally:
                release.set()
            worker.result(timeout=5)

        receipt = self.service.intent(self.client, "follow")
        self.assertEqual(self.store.shared_quota()["reserved"], int(lost))
        self.assertEqual(self.store.shared_quota()["used"], 2 if submitted else 1)
        self.assertIs(receipt["transmission_began"], submitted)
        if submitted:
            self.assertEqual(receipt["state"], "uncertain" if lost else "confirmed")
            self.assertNotIn("not_sent", receipt["result"])
        else:
            self.assertEqual(receipt["state"], "cancelled")
            self.assertEqual(receipt["result"], dict(reason="stop_guard", not_sent=True,
                workflow_owner="owner", intent_id="follow"))

        before = len(self.provider.calls)
        self.provider.confirmed = True
        self.reopen()
        self.service.reconcile_pending()
        self.assertEqual(self.enqueue("later")["state"], "cancelled")
        if lost:
            self.assertEqual(self.enqueue("follow")["state"], "confirmed")
        else:
            self.assertEqual(self.enqueue("follow"), receipt)
        self.assertEqual(self.provider.calls[before:], ["status", "lookup"] if lost else [])
        self.assertEqual(self.provider.recipients, [[RECIPIENT]] * (2 if submitted else 1))
        self.assertEqual(self.store.shared_quota()["reserved"], 0)
        self.assertEqual(self.store.pending_sends(), [])

    def test_stop_while_still_queued_during_quota_refresh(self):
        self.race("quota", "queued")

    def test_stop_during_draft_creation(self):
        self.race("create", "creating")

    def test_stop_during_draft_lookup(self):
        self.race("lookup", "draft")

    def test_stop_during_final_history_flush(self):
        self.race("flush", "sending")

    def test_stop_after_submission_keeps_confirmation(self):
        self.race("send", "sending")

    def test_stop_after_submission_with_lost_response_reconciles_once(self):
        self.race("send", "sending", lost=True)
