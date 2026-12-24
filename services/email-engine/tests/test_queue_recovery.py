"""HTTP receipts for integration intents saved before atomic enqueue."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from starlette.testclient import TestClient

from engine_email.http import create_app
from engine_email.models import IntegrationClient, Mailbox, Outgoing, Settings
from engine_email.service import EmailService, intent_request_id
from engine_email.store import Store


CLIENT = IntegrationClient(client_id="paper", secret="i" * 40, workflow_owner="paper", allowed_mailboxes=["box"])
OTHER = IntegrationClient(client_id="other", secret="o" * 40, workflow_owner="other", allowed_mailboxes=["box"])
BOX = Mailbox(ref="box", folder_id="folder", address="sender@example.test", project_id="project")
INTENTS = "/integrations/intents"
PATH = INTENTS + "/one"


class QueueRecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.settings = Settings(database=root / "ledger.db", integrations=(CLIENT, OTHER), mailboxes=(BOX,),
            read_token="r" * 40, send_token="s" * 40, api_token="test")
        self.body = dict(intent_id="one", category="cold_outreach",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            message=dict(project_id=BOX.project_id, mailbox=BOX.ref, from_address=BOX.address,
                to=["recipient@example.test"], subject="Test", body="Approved"),
            correlation=dict(stop_key=dict(contact_key="recipient@example.test", project_id=BOX.project_id)))

    def save_intent_only(self):
        # Older engines could commit the intent before starting the send transaction.
        stop = self.body["correlation"]["stop_key"]
        message = Outgoing(**self.body["message"], request_id=intent_request_id(CLIENT.client_id, "one"),
            category=self.body["category"], workflow_owner=CLIENT.workflow_owner,
            stop_key=stop, expires_at=self.body["expires_at"])
        store = Store(self.settings.database)
        intent, _ = store.begin_integration_intent(client_id=CLIENT.client_id, intent_id="one",
            request_id=message.request_id, payload_digest=message.digest(), workflow_owner=CLIENT.workflow_owner,
            project_id=BOX.project_id, mailbox=BOX.ref, category=message.category, correlation=self.body["correlation"],
            stop_contact_key=stop["contact_key"], stop_project_id=stop["project_id"])
        return intent

    @contextmanager
    def open_client(self, client=CLIENT):
        provider = Mock(account_id="fake")
        service = EmailService(self.settings, Store(self.settings.database), provider)
        with TestClient(create_app(service, background=False), raise_server_exceptions=False) as http:
            http.headers["Authorization"] = "Bearer " + client.secret
            yield http, service
            self.assertEqual(provider.mock_calls, [])

    def test_missing_send_is_uncertain_across_reopen(self):
        intent = self.save_intent_only()
        expected = dict(intent_id="one", client_id=CLIENT.client_id, request_id=intent["request_id"],
            category="cold_outreach", workflow_owner=CLIENT.workflow_owner, state="uncertain",
            transmission_began=True, updated_at=intent["created_at"], result={"error": "missing_send_record"})
        changed = {**self.body, "message": {**self.body["message"], "body": "Changed"}}
        for opening in (1, 2):
            with self.subTest(opening=opening), self.open_client() as (http, service):
                replies = [http.get(PATH), http.post(INTENTS, json=self.body), http.post(PATH + "/cancel")]
                conflict = http.post(INTENTS, json=changed)
                self.assertEqual((conflict.status_code, conflict.json()), (409, {"error": "intent_conflict"}))
                self.assertEqual([reply.status_code for reply in replies], [200, 200, 200])
                for reply in replies:
                    self.assertEqual(reply.json(), expected)
                    self.assertIs(reply.json()["transmission_began"], True)
                store = service.store
                self.assertEqual(store.integration_intent(CLIENT.client_id, "one"), intent)
                self.assertIsNone(store.send(intent["request_id"]))
                self.assertIsNone(store.cancellation_tombstone(CLIENT.client_id, "one"))
                self.assertEqual(store.pending_sends(), [])
                self.assertEqual(service.reconcile_pending(), [])
                with store.connect() as db:
                    for table in ("sends", "sender_reservations", "history_outbox"):
                        self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_never_submitted_id_is_tombstoned_only_for_that_client(self):
        intent = self.save_intent_only()
        with self.open_client(OTHER) as (http, service):
            self.assertEqual(http.get(PATH).status_code, 404)
            response = http.post(PATH + "/cancel")
            self.assertEqual(response.status_code, 200)
            tombstone = response.json()
            self.assertIs(tombstone["tombstone"], True)
            self.assertEqual(tombstone["client_id"], OTHER.client_id)
            self.assertIsNone(tombstone["request_id"])
            self.assertIs(tombstone["transmission_began"], False)
        with self.open_client(OTHER) as (http, service):
            self.assertEqual(http.get(PATH).json(), tombstone)
            self.assertEqual(http.post(PATH + "/cancel").json(), tombstone)
            conflict = http.post(INTENTS, json=self.body)
            self.assertEqual((conflict.status_code, conflict.json()["error"]), (409, "intent_cancelled"))
            self.assertEqual(service.store.integration_intent(CLIENT.client_id, "one"), intent)
            self.assertIsNone(service.store.cancellation_tombstone(CLIENT.client_id, "one"))
            self.assertEqual(service.store.pending_sends(), [])

    def test_queued_send_still_cancels_and_replays_without_a_tombstone(self):
        with self.open_client() as (http, service):
            queued = http.post(INTENTS, json=self.body)
            self.assertEqual((queued.status_code, queued.json()["state"]), (202, "queued"))
            response = http.post(PATH + "/cancel")
            self.assertEqual(response.status_code, 200)
            cancelled = response.json()
            self.assertEqual(cancelled["request_id"], queued.json()["request_id"])
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertEqual(cancelled["result"], {"reason": "integration_canceled", "not_sent": True})
            self.assertIs(cancelled["transmission_began"], False)
        with self.open_client() as (http, service):
            for reply in (http.get(PATH), http.post(INTENTS, json=self.body), http.post(PATH + "/cancel")):
                self.assertEqual((reply.status_code, reply.json()), (200, cancelled))
            self.assertIsNone(service.store.cancellation_tombstone(CLIENT.client_id, "one"))
            self.assertEqual(service.reconcile_pending(), [])
