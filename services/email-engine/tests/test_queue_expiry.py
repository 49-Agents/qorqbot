"""Approval deadlines at the service's provider calls, with a disposable ledger and history."""
import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from engine_email.fastmail import ProviderError
from engine_email.models import (
    HistoryConfig, IntegrationClient, IntentSubmission, Mailbox, Outgoing, Settings, SharedSender,
)
from engine_email.service import EmailService
from engine_email.store import Store


DEADLINE = datetime(2035, 1, 1, tzinfo=timezone.utc)
RECIPIENT = "recipient@example.test"
BOX = Mailbox(ref="box", folder_id="folder", address="own@example.test", project_id="project")
SENDER = SharedSender(ref="shared", address="shared@example.test", account_ref="account",
    project_scope="all", enabled=True, rolling_limit=2)
CLIENT = IntegrationClient(client_id="client", secret="i" * 40, workflow_owner="owner", allowed_mailboxes=[BOX.ref])


class DraftProvider:
    account_id = "fake"
    confirmed = False

    def __init__(self, after_call):
        self.after_call = after_call
        self.calls = []
        self.recipients = []
        self.drafts = {}

    def record(self, name):
        self.calls.append(name)
        self.after_call(name)

    def refresh_quota(self):
        self.record("quota")

    def create_draft(self, mailbox, message):
        identity = "draft-" + message.request_id
        self.drafts[identity] = message
        self.record("create")
        return {"id": identity}

    def find_draft(self, mailbox, request_id):
        self.record("find")
        identity = "draft-" + request_id
        return {"id": identity} if identity in self.drafts else None

    def get_message(self, mailbox, identity):
        if identity == "parent":
            self.record("parent")
            return {"internetMessageId": "<parent@example.test>"}
        message = self.drafts[identity]
        self.record("lookup")
        return {"id": identity, "requestId": message.request_id, "isDraft": True,
            "internetMessageId": "<draft@example.test>", "subject": message.subject,
            "body": {"content": message.body}, "from": {"emailAddress": {"address": message.from_address}},
            "toRecipients": [{"emailAddress": {"address": to}} for to in message.to],
            "inReplyTo": ["parent@example.test"] if message.reply_message_id else []}

    def composed_project_message(self, mailbox, message):
        self.record("compose")
        return message

    def attachments(self, mailbox, identity):
        self.record("list")
        return [{"id": a.filename, "name": a.filename, "contentType": a.content_type}
            for a in self.drafts[identity].attachments]

    def attachment(self, mailbox, identity, item_id):
        self.record(item_id)
        return next(a.content() for a in self.drafts[identity].attachments if a.filename == item_id)

    def send_draft(self, mailbox, identity, message):
        self.recipients.append(message.envelope_recipients())
        self.record("send")
        return {"id": "submission", "undoStatus": "final"}

    def submission(self, mailbox, identity, message):
        self.record("status")
        if self.confirmed:
            return {"id": "submission", "undoStatus": "final"}

    def close(self):
        pass


class QueueExpiryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(65537, 2048).public_key()
        cls.public_key = key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        self.clock = self.enterContext(patch("engine_email.service.datetime", wraps=datetime))

    def start(self, *, expire_at=None, error=None, **fields):
        self.clock.now.return_value = DEADLINE - timedelta(seconds=1)
        self.expire_at = expire_at

        def after_call(name):
            if name == self.expire_at:
                self.clock.now.return_value = DEADLINE
                if error:
                    raise error

        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        key = folder / "history.pub"
        key.write_bytes(self.public_key)
        history = HistoryConfig(database=str(folder / "history.db"), public_key_file=str(key), start_cursor="test")
        self.settings = Settings(database=folder / "store.db", history=history, integrations=(CLIENT,),
            mailboxes=(BOX,), shared_senders=(SENDER,), read_token="r" * 40, send_token="s" * 40, api_token="test")
        self.provider = DraftProvider(after_call)
        self.service = EmailService(self.settings, Store(self.settings.database), self.provider)
        self.message = Outgoing(request_id="one", mailbox=BOX.ref, project_id=BOX.project_id,
            from_address=SENDER.address, sender_ref=SENDER.ref, to=[RECIPIENT], subject="Test", body="Approved",
            expires_at=DEADLINE.isoformat(), **fields)

    def reopen(self):
        self.service.close()
        self.service = EmailService(self.settings, Store(self.settings.database), self.provider)

    def enqueue(self, identity="one"):
        intent = IntentSubmission.model_validate(dict(intent_id=identity, category="cold_outreach",
            expires_at=self.message.expires_at, message=self.message.model_dump(),
            correlation=dict(stop_key=dict(contact_key=RECIPIENT, project_id=BOX.project_id))))
        return self.service.submit_intent(CLIENT, intent)

    def assert_expired(self, calls):
        receipt = self.service.intent(CLIENT, "one")
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["result"]["error"], "approval_expired")
        self.assertIs(receipt["result"]["not_sent"], True)
        self.assertIs(receipt["transmission_began"], False)
        self.assertEqual(self.service.store.shared_quota()["used"], 0)
        self.reopen()
        self.assertEqual(self.service.reconcile_pending(), [])
        self.assertEqual(self.enqueue(), receipt)
        self.assertEqual(self.service.store.shared_quota()["used"], 0)
        self.assertEqual(self.provider.calls, calls)
        self.assertEqual(self.provider.recipients, [])
        return receipt["result"]

    def test_expiry_during_reservation_and_both_history_flushes(self):
        for boundary, calls in [("reserve-creating", []), ("flush-creating", []), ("reserve-draft", ["create"]),
                                ("flush-sending", ["create", "lookup", "list"])]:
            with self.subTest(boundary=boundary):
                self.start()
                rid = self.enqueue()["request_id"]
                store = self.service.store
                reserve, flush = store.reserve, store.flush_history

                def delayed_reserve(*args):
                    reserved, row = reserve(*args)
                    if boundary == "reserve-" + row["state"]:
                        self.clock.now.return_value = DEADLINE
                    return reserved, row

                def delayed_flush():
                    flush()
                    if boundary == "flush-" + store.send(rid)["state"]:
                        self.clock.now.return_value = DEADLINE + timedelta(seconds=1)

                with (patch.object(store, "reserve", delayed_reserve),
                      patch.object(store, "flush_history", delayed_flush)):
                    self.service.reconcile_pending()
                self.assert_expired(calls)

    def test_history_write_failure_is_visible_and_only_a_live_dispatcher_can_prove_expiry(self):
        for state, expired in [("creating", True), ("sending", True), ("sending", False)]:
            with self.subTest(state=state, expired=expired):
                self.start()
                rid = self.enqueue()["request_id"]
                append = self.service.history.append_sealed

                def fail(record):
                    if self.service.store.send(rid)["state"] == state:
                        if expired:
                            self.clock.now.return_value = DEADLINE
                        raise OSError("history unavailable")
                    append(record)

                with patch.object(self.service.history, "append_sealed", fail):
                    with self.assertRaisesRegex(OSError, "history unavailable"):
                        self.service.reconcile_pending()
                calls = [] if state == "creating" else ["create", "lookup", "list"]
                if expired:
                    self.assert_expired(calls)
                else:
                    self.assertEqual(self.service.store.send(rid)["state"], "sending")
                    self.clock.now.return_value = DEADLINE
                    self.reopen()
                    self.service.reconcile_pending()
                    receipt = self.enqueue()
                    self.assertTrue(receipt["transmission_began"])
                    self.assertNotIn("not_sent", receipt["result"])
                    self.assertEqual(self.service.store.shared_quota()["reserved"], 1)
                    self.assertEqual(self.provider.calls, calls + ["status"])
                    self.assertEqual(self.provider.recipients, [])

    def test_initial_and_resumed_draft_expiry(self):
        for resume in (False, True):
            for step, calls in [("lookup", ["create", "lookup"]), ("list", ["create", "lookup", "list"])]:
                with self.subTest(resume=resume, step=step):
                    self.start(expire_at=step)
                    rid = self.enqueue()["request_id"]
                    if resume:
                        with patch.object(self.service, "prepare_and_send", side_effect=InterruptedError):
                            with self.assertRaises(InterruptedError):
                                self.service.reconcile_pending()
                        self.assertEqual(self.service.store.send(rid)["state"], "draft")
                        self.reopen()
                    self.service.reconcile_pending()
                    self.assert_expired(calls)

    def test_expiry_during_create_forward_and_reply_checks(self):
        for step, fields, calls in [
            ("create", {}, ["create"]),
            ("verify", {"forward_message_id": "source"}, ["create", "lookup"]),
            ("compose", {"forward_message_id": "source"}, ["create", "lookup", "compose"]),
            ("verify", {"reply_message_id": "parent"}, ["create", "lookup"]),
            ("parent", {"reply_message_id": "parent"}, ["create", "lookup", "parent"]),
        ]:
            with self.subTest(step=step, fields=fields):
                self.start(expire_at=step, **fields)
                self.enqueue()
                verify = self.service.verify_draft

                def delayed_verify(*args, **kwargs):
                    if step == "verify":
                        self.clock.now.return_value = DEADLINE
                    return verify(*args, **kwargs)

                with patch.object(self.service, "verify_draft", delayed_verify):
                    self.service.reconcile_pending()
                self.assert_expired(calls)

    def test_legacy_send_checks_each_attachment_and_allows_no_deadline(self):
        files = [dict(filename=name, data_base64="eA==", sha256=hashlib.sha256(b"x").hexdigest())
            for name in ("first", "second")]
        calls = ["create", "lookup", "list", "first", "second"]
        for step in ("list", "first", "second", None):
            with self.subTest(step=step):
                self.start(expire_at=step or "lookup", attachments=files)
                message = self.message.model_copy(update={"sender_ref": None, "from_address": BOX.address,
                    "expires_at": self.message.expires_at if step else None})
                receipt = self.service.submit(message)
                self.reopen()
                self.assertEqual(self.service.submit(message), receipt)
                if step:
                    self.assertEqual(receipt["state"], "failed")
                    self.assertEqual(receipt["result"]["error"], "approval_expired")
                    self.assertTrue(receipt["result"]["not_sent"])
                    self.assertEqual(self.provider.calls, calls[:calls.index(step) + 1])
                    self.assertEqual(self.provider.recipients, [])
                else:
                    self.assertEqual(receipt["state"], "sent")
                    self.assertEqual(self.provider.calls, calls + ["send", "lookup"])
                    self.assertEqual(self.provider.recipients, [[RECIPIENT]])

    def test_expired_pre_dispatch_errors_keep_diagnostics_without_retry(self):
        for step, calls in [("quota", ["quota"]), ("create", ["create"]), ("lookup", ["create", "lookup"]),
                            ("list", ["create", "lookup", "list"])]:
            with self.subTest(step=step):
                self.start(expire_at=step, error=ProviderError("offline", status=503, uncertain=True))
                if step == "quota":
                    self.service.outlook_provider = self.provider
                self.enqueue()
                self.service.reconcile_pending(scheduled=True)
                diagnostics = self.assert_expired(calls)["reconciliation"]
                self.assertEqual(diagnostics["failure"], {"stage": "quota" if step == "quota" else "draft",
                    "code": "offline", "provider_status": 503})
                self.assertIsNone(diagnostics["next_check_at"])

    def test_expiry_during_recovery_of_an_interrupted_create(self):
        for outcome in ("found", "missing", "error"):
            with self.subTest(outcome=outcome):
                error = ProviderError("offline", status=503) if outcome == "error" else None
                self.start(expire_at="find", error=error)
                rid = self.enqueue()["request_id"]
                with patch.object(self.service.store, "save_send", side_effect=InterruptedError):
                    with self.assertRaises(InterruptedError):
                        self.service.reconcile_pending()
                self.assertEqual(self.service.store.send(rid)["state"], "creating")
                self.reopen()
                if outcome == "missing":
                    self.provider.drafts.clear()
                self.service.reconcile_pending()
                result = self.assert_expired(["create", "find"])
                if error:
                    self.assertEqual(result["reconciliation"]["failure"]["code"], "offline")

    def test_blocked_lookup_allows_enqueue_and_reads_before_expiry(self):
        self.start()
        first = self.enqueue()
        entered, release = Event(), Event()
        lookup = self.provider.get_message

        def blocked(*args):
            entered.set()
            self.assertTrue(release.wait(6))
            return lookup(*args)

        with patch.object(self.provider, "get_message", blocked), ThreadPoolExecutor(3) as pool:
            worker = pool.submit(self.service.reconcile_pending)
            try:
                self.assertTrue(entered.wait(2))
                got = pool.submit(self.service.intent, CLIENT, "one").result(timeout=2)
                self.assertEqual(got["request_id"], first["request_id"])
                queued = pool.submit(self.enqueue, "two").result(timeout=2)
                self.assertEqual(queued["state"], "queued")
                self.assertEqual(pool.submit(self.enqueue, "two").result(timeout=2), queued)
                self.clock.now.return_value = DEADLINE
            finally:
                release.set()
            worker.result(timeout=2)
        self.assertEqual(self.service.cancel_intent(CLIENT, "two")["state"], "cancelled")
        self.assert_expired(["create", "lookup"])

    def test_uncertain_or_interrupted_submission_across_expiry_reconciles_without_resend(self):
        for error, state in [(ProviderError("offline", uncertain=True), "uncertain"), (InterruptedError(), "sending")]:
            with self.subTest(state=state):
                self.start(expire_at="send", error=error)
                rid = self.enqueue()["request_id"]
                if state == "sending":
                    with self.assertRaises(InterruptedError):
                        self.service.reconcile_pending()
                else:
                    self.service.reconcile_pending()
                self.reopen()
                self.assertEqual(self.service.store.send(rid)["state"], state)
                self.service.reconcile_pending()
                receipt = self.enqueue()
                self.assertEqual(receipt["state"], state)
                self.assertTrue(receipt["transmission_began"])
                self.assertNotIn("not_sent", receipt["result"])
                self.assertEqual(self.service.store.shared_quota()["reserved"], 1)
                self.provider.confirmed = True
                self.service.reconcile_pending()
                self.assertEqual(self.enqueue()["state"], "confirmed")
                self.assertEqual(self.service.store.shared_quota()["used"], 1)
                self.assertEqual(self.provider.calls,
                    ["create", "lookup", "list", "send", "status", "status", "lookup"])
                self.assertEqual(self.provider.recipients, [[RECIPIENT]])

    def test_on_time_send_is_durable_and_only_the_next_expired_send_releases_quota(self):
        self.start()
        rid = self.enqueue()["request_id"]
        send = self.provider.send_draft

        def check_boundary(*args):
            self.assertEqual(Store(self.settings.database).send(rid)["state"], "sending")
            with self.service.store.connect() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM history_outbox").fetchone())
            return send(*args)

        with patch.object(self.provider, "send_draft", check_boundary):
            self.service.reconcile_pending()
        self.assertEqual(self.enqueue()["state"], "confirmed")
        self.enqueue("two")
        self.expire_at = "create"
        self.service.reconcile_pending()
        self.reopen()
        self.assertEqual(self.enqueue("two")["result"]["error"], "approval_expired")
        self.assertEqual(self.service.store.shared_quota()["used"], 1)
        self.assertEqual(self.service.store.shared_quota()["reserved"], 0)
        self.assertEqual(self.provider.calls, ["create", "lookup", "list", "send", "lookup", "create"])
        self.assertEqual(self.provider.recipients, [[RECIPIENT]])
