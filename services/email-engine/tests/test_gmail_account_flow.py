"""The Gmail provider under the engine's real account service and ledger: metadata, sends, receipts, changes.

Proves the provider protocol end to end (``AccountMailService`` + ``Store`` + ``Gmail``), offline: ``FakeGoogle`` answers over an
``httpx.MockTransport`` and the ledger is a SQLite file in a temporary folder. All values are synthetic.
"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from engine_email.account import AccountAction, AccountMailService
from engine_email.fastmail import ProviderError
from engine_email.gmail import Gmail
from engine_email.store import Store
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle, mail

ACCOUNT = "g0123456789abcdef"


def act(kind, request_id="request-1", **fields):
    return AccountAction.model_validate({"request_id": request_id, "account_id": ACCOUNT, "action": kind, **fields})


def send_action(request_id="request-1", **fields):
    return act("send", request_id, identity_id=ADDRESS, from_address=ADDRESS, to=["bob@example.test"], subject="Plan",
        body="Hello Bob", **fields)


class FlowCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "engine.sqlite3"
        self.google = FakeGoogle()
        self.gmail = Gmail(ACCOUNT, ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(self.gmail.close)
        self.store = Store(self.database)
        self.service = AccountMailService(SimpleNamespace(mailboxes=(), history=None), self.store, self.gmail)

    def sends(self):
        return self.google.calls("POST", "^/drafts/send$")


class MetadataAndReadTests(FlowCase):
    def test_metadata_is_the_surface_the_tools_read(self):
        metadata = self.service.metadata()
        self.assertEqual(metadata["account_id"], ACCOUNT)
        self.assertEqual(metadata["capabilities"], ["https://www.googleapis.com/auth/gmail.modify"])
        self.assertEqual(metadata["account_capabilities"], ["https://www.googleapis.com/auth/gmail.modify"])
        self.assertEqual(metadata["actions"], ["message_update", "message_delete", "folder_create", "folder_update",
            "folder_delete", "create_draft", "update_draft", "send"])
        self.assertEqual([item["email"] for item in metadata["identities"]], [ADDRESS])
        self.assertEqual(metadata["folder_state"], self.service.folders()["state"])
        self.assertEqual(metadata["folders"][0]["id"], "INBOX")

    def test_search_message_and_attachment_pass_through(self):
        message_id = self.google.add_message(mail(attachments=[("a.txt", "text/plain", b"data")]))
        self.assertEqual(self.service.search({"limit": "10", "position": "0"})["ids"], [message_id])
        self.assertEqual(self.service.message(message_id)["message"]["id"], message_id)
        self.assertEqual(self.service.attachment(message_id, "1"), b"data")
        with self.assertRaises(ValueError):
            self.service.search({"nonsense": "x"})


class SendThroughTheLedgerTests(FlowCase):
    def test_a_send_completes_once_and_replays_without_sending_again(self):
        receipt = self.service.apply(send_action())
        self.assertEqual((receipt["state"], receipt["account_id"], receipt["action"]), ("completed", ACCOUNT, "send"))
        self.assertEqual(set(receipt["result"]), {"draft_id", "submission"})
        sent = receipt["result"]["submission"]["submission"]
        self.assertEqual((sent["labelIds"], sent["undoStatus"]), (["SENT"], "final"))
        self.assertEqual(self.service.apply(send_action()), receipt)
        self.assertEqual(self.service.receipt("request-1"), receipt)
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(len(self.google.calls("POST", "^/drafts$")), 1)

    def test_the_same_request_id_with_other_content_is_a_conflict(self):
        self.service.apply(send_action())
        with self.assertRaises(ProviderError) as caught:
            self.service.apply(act("send", "request-1", identity_id=ADDRESS, from_address=ADDRESS, to=["bob@example.test"],
                subject="Changed", body="Hello Bob"))
        self.assertEqual((caught.exception.code, caught.exception.status), ("account_request_conflict", 409))
        self.assertEqual(len(self.sends()), 1)

    def test_a_lost_answer_is_uncertain_and_a_later_receipt_finds_the_sent_copy(self):
        self.google.lose_answer("POST", "/drafts/send")
        receipt = self.service.apply(send_action("request-lost"))
        self.assertEqual((receipt["state"], receipt["result"]["error"]), ("uncertain", "unavailable"))
        self.assertIn("draft_id", receipt["result"])
        reconciled = self.service.receipt("request-lost")
        self.assertEqual(reconciled["state"], "completed")
        self.assertEqual(self.google.messages[reconciled["result"]["submission"]["emailId"]]["labels"], ["SENT"])
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.service.apply(send_action("request-lost"))["state"], "completed")
        self.assertEqual(len(self.sends()), 1)

    def test_an_unsent_uncertain_send_stays_uncertain_and_is_never_repeated(self):
        self.google.fail("POST", "/drafts/send", 503)
        receipt = self.service.apply(send_action("request-down"))
        self.assertEqual((receipt["state"], receipt["result"]["error"], receipt["result"]["provider_status"]), ("uncertain", "unavailable", 503))
        for _ in range(3):
            self.assertEqual(self.service.receipt("request-down")["state"], "uncertain")
            self.assertEqual(self.service.apply(send_action("request-down"))["state"], "uncertain")
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(len(self.google.drafts), 1)

    def test_a_refusal_is_a_failed_receipt_with_the_fixed_code(self):
        self.google.fail("POST", "/drafts/send", 403, {"error": {"message": "mentions " + ADDRESS,
            "errors": [{"reason": "insufficientPermissions"}]}})
        receipt = self.service.apply(send_action("request-refused"))
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["result"]["error"], "scope_missing")
        self.assertEqual(receipt["result"]["provider_status"], 403)
        self.assertEqual(receipt["result"]["provider_error"], {"type": "insufficientPermissions"})
        self.assertNotIn(ADDRESS, json.dumps(receipt["result"]))

    def test_an_existing_draft_for_the_request_stops_the_send(self):
        self.gmail.account_create_draft(send_action("request-clash"))
        receipt = self.service.apply(send_action("request-clash"))
        self.assertEqual((receipt["state"], receipt["result"]["error"]), ("failed", "account_draft_request_collision"))
        self.assertEqual(self.sends(), [])
        self.assertEqual(len(self.google.drafts), 1)

    def test_a_sender_that_is_not_an_identity_sends_nothing(self):
        receipt = self.service.apply(act("send", "request-stranger", identity_id="stranger@example.test",
            from_address="stranger@example.test", to=["bob@example.test"], subject="Plan", body="Hello"))
        self.assertEqual((receipt["state"], receipt["result"]["error"]), ("failed", "account_sender_identity_denied"))
        self.assertEqual((self.sends(), self.google.calls("POST", "^/drafts$")), ([], []))

    def test_another_accounts_action_is_refused(self):
        other = AccountAction.model_validate({"request_id": "request-x", "account_id": "g1111111111111111", "action": "send",
            "identity_id": ADDRESS, "from_address": ADDRESS, "to": ["bob@example.test"], "subject": "Plan", "body": "Hello"})
        with self.assertRaises(ProviderError) as caught:
            self.service.apply(other)
        self.assertEqual((caught.exception.code, caught.exception.status), ("account_identity_mismatch", 409))
        self.assertEqual(self.google.requests, [])


class ChangesThroughTheLedgerTests(FlowCase):
    def test_a_label_change_completes_and_a_stale_one_fails(self):
        message_id = self.google.add_message(mail(), ("INBOX", "UNREAD"))
        state = str(self.google.messages[message_id]["history"])
        done = self.service.apply(act("message_update", "request-seen", message_id=message_id, seen=True, expected_state=state))
        self.assertEqual(done["state"], "completed")
        self.assertEqual(self.google.messages[message_id]["labels"], ["INBOX"])
        stale = self.service.apply(act("message_update", "request-stale", message_id=message_id, flagged=True, expected_state=state))
        self.assertEqual((stale["state"], stale["result"]["error"]), ("failed", "jmap_stateMismatch"))
        self.assertEqual(self.google.messages[message_id]["labels"], ["INBOX"])

    def test_permanent_delete_is_refused_and_nothing_is_called(self):
        message_id = self.google.add_message(mail())
        receipt = self.service.apply(act("message_delete", "request-delete", message_id=message_id, expected_state="1"))
        self.assertEqual((receipt["state"], receipt["result"]["error"]), ("failed", "not_supported"))
        self.assertEqual(self.google.requests, [])
        self.assertIn(message_id, self.google.messages)

    def test_vacation_and_masked_email_actions_are_refused(self):
        for kind, field in (("vacation_set", {"vacation": {"isEnabled": True}}), ("masked_email_set", {"masked_email": {"id": "x"}})):
            with self.subTest(kind=kind):
                receipt = self.service.apply(act(kind, "request-" + kind, **field))
                self.assertEqual(receipt["state"], "failed")
                self.assertEqual(receipt["result"]["provider_status"], 501)

    def test_folders_and_drafts(self):
        created = self.service.apply(act("folder_create", "request-folder", name="Projects"))
        self.assertEqual(created["state"], "completed")
        label = created["result"]["folder"]["id"]
        renamed = self.service.apply(act("folder_update", "request-rename", folder_id=label, name="Work",
            expected_state=self.service.folders()["state"]))
        self.assertEqual(renamed["state"], "completed")
        self.assertEqual(self.google.labels[label][0], "Work")
        protected = self.service.apply(act("folder_delete", "request-protected", folder_id="INBOX",
            expected_state=self.service.folders()["state"]))
        self.assertEqual((protected["state"], protected["result"]["error"]), ("failed", "account_protected_folder"))
        draft = self.service.apply(act("create_draft", "request-draft", from_address=ADDRESS, to=["bob@example.test"],
            subject="Plan", body="Hello"))
        self.assertEqual(draft["state"], "completed")
        updated = self.service.apply(act("update_draft", "request-draft-2", message_id=draft["result"]["draft"]["id"],
            expected_state=draft["result"]["expected_state"], from_address=ADDRESS, to=["bob@example.test"], subject="Plan 2", body="Hi"))
        self.assertEqual(updated["state"], "completed")
        self.assertEqual(len(self.google.drafts), 1)
        removed = self.service.apply(act("folder_delete", "request-delete-folder", folder_id=label,
            expected_state=self.service.folders()["state"]))
        self.assertEqual(removed["state"], "completed")
        self.assertNotIn(label, self.google.labels)


class NoSecretsStoredTests(FlowCase):
    def test_no_key_or_token_reaches_the_ledger_or_the_database_file(self):
        self.service.apply(send_action("request-secret-check"))
        self.google.fail("POST", "/drafts/send", 503, {"error": {"message": CLIENT_SECRET + REFRESH_TOKEN}})
        self.service.apply(send_action("request-secret-check-2"))
        rows = json.dumps([self.store.account_operation(name) for name in ("request-secret-check", "request-secret-check-2")])
        content = rows.encode() + self.database.read_bytes()
        for secret in (CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, "test-access-"):
            self.assertNotIn(secret.encode(), content, secret)


if __name__ == "__main__":
    unittest.main()
