"""Gmail provider changes that do not send: labels, moves, trash, folders (labels), drafts.

Offline: ``test_gmail_fake.FakeGoogle`` answers over an ``httpx.MockTransport``. All values are synthetic.
"""

import base64
import hashlib
import re
import unittest

from engine_email.account import AccountAction
from engine_email.fastmail import ProviderError
from engine_email.gmail import Gmail
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle, mail

ACCOUNT = "g0123456789abcdef"


def action(kind, request_id="request-1", **fields):
    return AccountAction.model_validate({"request_id": request_id, "account_id": ACCOUNT, "action": kind, **fields})


def compose(kind="create_draft", **fields):
    base = {"from_address": ADDRESS, "to": ["bob@example.test"], "subject": "Plan", "body": "Hello Bob"}
    return action(kind, **{**base, **fields})


def attachment(name, content, content_type="text/plain"):
    return {"filename": name, "content_type": content_type, "data_base64": base64.b64encode(content).decode(),
        "sha256": hashlib.sha256(content).hexdigest()}


class GmailCase(unittest.TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        self.gmail = Gmail(ACCOUNT, ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(self.gmail.close)

    def error_of(self, call, *args, **kwargs):
        with self.assertRaises(ProviderError) as caught:
            call(*args, **kwargs)
        return caught.exception

    def state(self, message_id):
        return str(self.google.messages[message_id]["history"])

    def writes(self):
        return [item for item in self.google.requests if item.method != "GET"]


class MessageUpdateTests(GmailCase):
    def update(self, message_id, expected=None, **fields):
        change = action("message_update", message_id=message_id, expected_state=expected or self.state(message_id), **fields)
        return self.gmail.account_update_message(message_id, change, expected_state=change.expected_state)

    def labels(self, message_id):
        return set(self.google.messages[message_id]["labels"])

    def test_seen_and_flagged_are_labels(self):
        message_id = self.google.add_message(mail(), ("INBOX", "UNREAD"))
        result = self.update(message_id, seen=True, flagged=True)
        self.assertEqual(self.labels(message_id), {"INBOX", "STARRED"})
        self.assertEqual(result["message_id"], message_id)
        self.assertEqual(set(result["provider"]["labelIds"]), {"INBOX", "STARRED"})
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0].body, {"addLabelIds": ["STARRED"], "removeLabelIds": ["UNREAD"]})
        self.update(message_id, seen=False, flagged=False)
        self.assertEqual(self.labels(message_id), {"INBOX", "UNREAD"})

    def test_user_labels_by_id_and_system_labels_refused(self):
        label = self.google.add_label("tag")
        message_id = self.google.add_message(mail(), ("INBOX",))
        self.update(message_id, add_keywords=[label])
        self.assertEqual(self.labels(message_id), {"INBOX", label})
        self.update(message_id, remove_keywords=[label])
        self.assertEqual(self.labels(message_id), {"INBOX"})
        before = len(self.writes())
        for fields in ({"add_keywords": ["TRASH"]}, {"remove_keywords": ["INBOX"]}, {"add_keywords": ["Label_999"]}):
            with self.subTest(fields=fields):
                self.assertEqual(self.error_of(self.update, message_id, **fields).code, "account_label_not_found")
        self.assertEqual(len(self.writes()), before)

    def test_moves(self):
        label = self.google.add_label("tag")
        message_id = self.google.add_message(mail(), ("INBOX",))
        self.update(message_id, move_to_folder_id=label)
        self.assertEqual(self.labels(message_id), {label})
        self.update(message_id, move_to_folder_id="INBOX")
        self.assertEqual(self.labels(message_id), {label, "INBOX"})
        self.update(message_id, move_to_folder_id="ARCHIVE")
        self.assertEqual(self.labels(message_id), {label})
        self.update(message_id, move_to_folder_id="INBOX")
        self.update(message_id, move_to_folder_id="SPAM")
        self.assertEqual(self.labels(message_id), {label, "SPAM"})
        self.assertEqual(self.writes()[2].body, {"addLabelIds": [], "removeLabelIds": ["INBOX"]})

    def test_moving_to_trash_uses_the_trash_call(self):
        message_id = self.google.add_message(mail(), ("INBOX",))
        self.update(message_id, move_to_folder_id="TRASH")
        self.assertEqual([item.path for item in self.writes()], [f"/messages/{message_id}/trash"])
        self.assertIn("TRASH", self.labels(message_id))

    def test_unusable_destinations_are_refused_without_a_write(self):
        message_id = self.google.add_message(mail(), ("INBOX",))
        for folder, code in (("SENT", "account_folder_write_denied"), ("DRAFT", "account_folder_write_denied"),
                ("Label_404", "account_folder_not_found")):
            with self.subTest(folder=folder):
                self.assertEqual(self.error_of(self.update, message_id, move_to_folder_id=folder).code, code)
        self.assertEqual(self.writes(), [])

    def test_trash_and_restore(self):
        message_id = self.google.add_message(mail(), ("INBOX", "UNREAD"))
        self.update(message_id, trash=True)
        self.assertIn("TRASH", self.labels(message_id))
        self.assertEqual([item.path for item in self.writes()], [f"/messages/{message_id}/trash"])
        self.update(message_id, restore=True)
        self.assertNotIn("TRASH", self.labels(message_id))
        self.assertEqual(self.writes()[-1].path, f"/messages/{message_id}/untrash")

    def test_a_stale_state_is_refused_and_writes_nothing(self):
        message_id = self.google.add_message(mail(), ("INBOX", "UNREAD"))
        old = self.state(message_id)
        self.update(message_id, seen=True)
        before = len(self.writes())
        error = self.error_of(self.update, message_id, expected=old, flagged=True)
        self.assertEqual((error.code, error.status, error.uncertain), ("jmap_stateMismatch", 400, False))
        self.assertEqual(len(self.writes()), before)
        self.update(message_id, expected=self.state(message_id), flagged=True)

    def test_answered_has_no_gmail_equivalent(self):
        message_id = self.google.add_message(mail(), ("INBOX",))
        self.assertEqual(self.error_of(self.update, message_id, answered=True).code, "not_supported")
        self.assertEqual(self.google.requests, [])

    def test_a_change_already_in_place_writes_nothing(self):
        message_id = self.google.add_message(mail(), ("INBOX",))
        result = self.update(message_id, seen=True)
        self.assertEqual(self.writes(), [])
        self.assertEqual(result["provider"]["labelIds"], ["INBOX"])

    def test_unknown_message(self):
        change = action("message_update", message_id="m-missing", expected_state="1", seen=True)
        self.assertEqual(self.error_of(self.gmail.account_update_message, "m-missing", change, expected_state="1").code, "not_found")

    def test_a_lost_answer_to_a_label_change_is_uncertain(self):
        message_id = self.google.add_message(mail(), ("INBOX", "UNREAD"))
        self.google.drop_connection("POST", f"/messages/{message_id}/modify")
        error = self.error_of(self.update, message_id, seen=True)
        self.assertEqual((error.code, error.uncertain), ("unavailable", True))
        self.google.fail("POST", f"/messages/{message_id}/modify", 503)
        self.assertTrue(self.error_of(self.update, message_id, expected=self.state(message_id), seen=True).uncertain)
        self.google.fail("POST", f"/messages/{message_id}/modify", 403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})
        refused = self.error_of(self.update, message_id, expected=self.state(message_id), seen=True)
        self.assertEqual((refused.code, refused.uncertain), ("scope_missing", False))

    def test_no_message_is_ever_deleted_for_good(self):
        message_id = self.google.add_message(mail())
        error = self.error_of(self.gmail.account_delete_message, message_id, expected_state="1")
        self.assertEqual((error.code, error.status), ("not_supported", 501))
        self.assertEqual(self.google.requests, [])
        self.assertIn(message_id, self.google.messages)


class FolderTests(GmailCase):
    def state(self):
        return self.gmail.account_folder_catalog()["state"]

    def test_create_plain_and_nested(self):
        created = self.gmail.account_create_folder("Projects")
        self.assertEqual(created["folder"]["name"], "Projects")
        self.assertEqual(created["folder"]["type"], "user")
        nested = self.gmail.account_create_folder("Alpha", parent_id=created["folder"]["id"])
        self.assertEqual(nested["folder"]["name"], "Projects/Alpha")
        self.assertEqual(self.writes()[-1].body["name"], "Projects/Alpha")
        self.assertIn(created["folder"]["id"], self.google.labels)
        self.assertEqual(self.error_of(self.gmail.account_create_folder, "x", parent_id="INBOX").code, "account_protected_folder")
        self.assertEqual(self.error_of(self.gmail.account_create_folder, "x", parent_id="Label_404").code, "account_folder_not_found")
        self.assertEqual(self.error_of(self.gmail.account_create_folder, "Projects").code, "conflict")

    def test_rename_checks_the_state_and_only_touches_user_labels(self):
        label = self.google.add_label("old")
        result = self.gmail.account_rename_folder(label, "new", expected_state=self.state())
        self.assertEqual((result["folder_id"], result["name"]), (label, "new"))
        self.assertEqual(self.google.labels[label][0], "new")
        stale = self.state()
        self.google.add_label("other")
        error = self.error_of(self.gmail.account_rename_folder, label, "newer", expected_state=stale)
        self.assertEqual((error.code, error.status), ("jmap_stateMismatch", 400))
        self.assertEqual(self.google.labels[label][0], "new")
        for protected_id in ("INBOX", "ARCHIVE", "SENT", "CATEGORY_PERSONAL"):
            with self.subTest(folder=protected_id):
                self.assertEqual(self.error_of(self.gmail.account_rename_folder, protected_id, "x", expected_state=self.state()).code,
                    "account_protected_folder")
        self.assertEqual(self.error_of(self.gmail.account_rename_folder, "Label_404", "x", expected_state=self.state()).code,
            "account_folder_not_found")
        self.assertEqual(self.error_of(self.gmail.account_rename_folder, label, "x", expected_state=self.state(),
            protected={label}).code, "account_protected_folder")

    def test_delete_leaves_the_messages(self):
        label = self.google.add_label("gone")
        message_id = self.google.add_message(mail(), ("INBOX", label))
        result = self.gmail.account_delete_folder(label, expected_state=self.state())
        self.assertEqual(result["folder_id"], label)
        self.assertNotIn(label, self.google.labels)
        self.assertIn(message_id, self.google.messages)
        self.assertEqual(self.error_of(self.gmail.account_delete_folder, "TRASH", expected_state=self.state()).code,
            "account_protected_folder")
        self.assertEqual(self.error_of(self.gmail.account_delete_folder, "../x", expected_state="1").code, "invalid_account_folder_id")

    def test_delete_with_a_stale_state_changes_nothing(self):
        label = self.google.add_label("kept")
        stale = self.state()
        self.google.add_label("other")
        self.assertEqual(self.error_of(self.gmail.account_delete_folder, label, expected_state=stale).code, "jmap_stateMismatch")
        self.assertIn(label, self.google.labels)
        self.assertEqual(self.writes(), [])

    def test_vacation_and_masked_email_do_not_exist(self):
        for call in (self.gmail.account_set_vacation, self.gmail.account_set_masked_email):
            self.assertEqual(self.error_of(call, {}).status, 501)

    def writes(self):
        return [item for item in self.google.requests if item.method != "GET"]


class DraftTests(GmailCase):
    def draft_mail(self, draft_id):
        return self.google.parsed(self.google.drafts[draft_id])

    def test_create_builds_the_approved_mime(self):
        result = self.gmail.account_create_draft(compose(cc=["cc@example.test"], bcc=["bcc@example.test"], from_name="Owner"))
        draft_id = result["draft"]["id"]
        self.assertEqual(set(result), {"draft", "expected_state"})
        self.assertEqual(set(result["draft"]), {"id", "messageId", "threadId"})
        self.assertEqual(result["draft"]["messageId"], self.google.drafts[draft_id])
        self.assertEqual(result["expected_state"], str(self.google.messages[result["draft"]["messageId"]]["history"]))
        message = self.draft_mail(draft_id)
        self.assertEqual(str(message["Subject"]), "Plan")
        self.assertEqual(message["From"].addresses[0].addr_spec, ADDRESS)
        self.assertEqual(message["From"].addresses[0].display_name, "Owner")
        self.assertEqual([item.addr_spec for item in message["To"].addresses], ["bob@example.test"])
        self.assertEqual(str(message["Cc"]), "cc@example.test")
        self.assertEqual(str(message["Bcc"]), "bcc@example.test")
        self.assertEqual(str(message["X-Qorqut-Request"]), "request-1")
        self.assertRegex(str(message["Message-ID"]), r"^<qorqut\.account\.[0-9a-f]{40}@example\.test>$")
        self.assertEqual(str(message["Message-ID"]), self.gmail.message_id_for("request-1"))
        self.assertEqual(message.get_body(("plain",)).get_content().strip(), "Hello Bob")
        self.assertEqual(self.google.messages[self.google.drafts[draft_id]]["labels"], ["DRAFT"])

    def test_message_id_is_stable_per_request_and_account(self):
        other = Gmail("g1111111111111111", ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(other.close)
        self.assertEqual(self.gmail.message_id_for("request-1"), self.gmail.message_id_for("request-1"))
        self.assertNotEqual(self.gmail.message_id_for("request-1"), self.gmail.message_id_for("request-2"))
        self.assertNotEqual(self.gmail.message_id_for("request-1"), other.message_id_for("request-1"))

    def test_attachments_and_non_ascii_text(self):
        result = self.gmail.account_create_draft(compose(subject="Grüße ✓", body="Größe: 5 €",
            attachments=[attachment("a.txt", b"data"), attachment("b.bin", b"\x00\xff", "application/octet-stream")]))
        message = self.draft_mail(result["draft"]["id"])
        self.assertEqual(str(message["Subject"]), "Grüße ✓")
        self.assertEqual(message.get_body(("plain",)).get_content().strip(), "Größe: 5 €")
        self.assertEqual([(part.get_filename(), part.get_payload(decode=True)) for part in message.iter_attachments()],
            [("a.txt", b"data"), ("b.bin", b"\x00\xff")])

    def test_reply_joins_the_thread_with_the_parents_threading_headers(self):
        parent = self.google.add_message(mail(message_id="<parent@example.test>", headers={"References": "<root@example.test>"}),
            thread="t-parent")
        result = self.gmail.account_create_draft(compose(reply_message_id=parent))
        self.assertEqual(result["draft"]["threadId"], "t-parent")
        self.assertEqual(self.google.calls("POST", "^/drafts$")[0].body["message"]["threadId"], "t-parent")
        message = self.draft_mail(result["draft"]["id"])
        self.assertEqual(str(message["In-Reply-To"]), "<parent@example.test>")
        self.assertEqual(str(message["References"]), "<root@example.test> <parent@example.test>")

    def test_reply_to_a_message_without_an_id_is_refused(self):
        parent = self.google.add_message(mail())
        self.assertEqual(self.error_of(self.gmail.account_create_draft, compose(reply_message_id=parent)).code,
            "account_source_missing_message_id")
        self.assertEqual(self.google.calls("POST", "^/drafts$"), [])

    def test_forward_quotes_the_original_and_carries_its_attachments(self):
        original = self.google.add_message(mail(sender="Zoe <zoe@example.test>", subject="Original", body="original words",
            attachments=[("keep.txt", "text/plain", b"kept")]))
        result = self.gmail.account_create_draft(compose(forward_message_id=original, body="See below"))
        message = self.draft_mail(result["draft"]["id"])
        text = message.get_body(("plain",)).get_content()
        self.assertIn("See below", text)
        self.assertIn("---------- Forwarded message ----------", text)
        self.assertIn("From: zoe@example.test", text)
        self.assertIn("original words", text)
        self.assertEqual([(part.get_filename(), part.get_payload(decode=True)) for part in message.iter_attachments()],
            [("keep.txt", b"kept")])

    def test_forwarding_a_truncated_message_is_refused(self):
        original = self.google.add_message(mail(body="x" * 200_000))
        self.assertEqual(self.error_of(self.gmail.account_create_draft, compose(forward_message_id=original)).code,
            "account_source_body_truncated")
        self.assertEqual(self.google.calls("POST", "^/drafts$"), [])

    def test_sender_must_be_an_identity_without_overrides(self):
        self.google.send_as.append({"sendAsEmail": "alias@example.test", "verificationStatus": "accepted"})
        self.google.send_as.append({"sendAsEmail": "reply@example.test", "replyToAddress": "x@example.test", "verificationStatus": "accepted"})
        self.assertEqual(self.gmail.account_create_draft(compose(from_address="alias@example.test"))["draft"]["id"][:2], "r-")
        for fields in ({"from_address": "stranger@example.test"}, {"from_address": "reply@example.test"},
                {"identity_id": "alias@example.test"}, {"identity_id": "unknown@example.test"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.error_of(self.gmail.account_create_draft, compose(**fields)).code, "account_sender_identity_denied")
        self.assertEqual(len(self.google.calls("POST", "^/drafts$")), 1)

    def test_a_lost_answer_to_a_draft_create_is_uncertain(self):
        self.google.drop_connection("POST", "/drafts")
        error = self.error_of(self.gmail.account_create_draft, compose())
        self.assertEqual((error.code, error.uncertain), ("unavailable", True))
        self.google.fail("POST", "/drafts", 400, {"error": {"errors": [{"reason": "invalidArgument"}]}})
        self.assertFalse(self.error_of(self.gmail.account_create_draft, compose()).uncertain)

    def test_state_read_failure_after_a_saved_draft_is_not_an_error(self):
        self.google.fail("GET", r"/messages/[^/]+", 503)
        result = self.gmail.account_create_draft(compose())
        self.assertIsNone(result["expected_state"])
        self.assertEqual(len(self.google.drafts), 1)

    def test_update_replaces_the_content_in_place_by_draft_id_or_message_id(self):
        created = self.gmail.account_create_draft(compose())
        draft_id, first_message = created["draft"]["id"], created["draft"]["messageId"]
        updated = self.gmail.account_update_draft(compose("update_draft", message_id=draft_id,
            expected_state=created["expected_state"], subject="Plan v2", body="Revised"))
        self.assertEqual(updated["draft"]["id"], draft_id)
        self.assertNotEqual(updated["draft"]["messageId"], first_message)
        self.assertEqual((updated["replaces"], updated["old_draft_retained"]), (first_message, False))
        self.assertNotIn(first_message, self.google.messages)
        self.assertEqual(str(self.draft_mail(draft_id)["Subject"]), "Plan v2")
        self.assertEqual(self.google.calls("PUT", "^/drafts/")[0].path, f"/drafts/{draft_id}")
        # a search returns message ids: the draft that holds one is found
        by_message = self.gmail.account_update_draft(compose("update_draft", message_id=updated["draft"]["messageId"],
            expected_state=updated["expected_state"], subject="Plan v3"))
        self.assertEqual(by_message["draft"]["id"], draft_id)
        self.assertEqual(str(self.draft_mail(draft_id)["Subject"]), "Plan v3")
        self.assertEqual(len(self.google.drafts), 1)

    def test_update_refuses_a_stale_state_and_a_message_that_is_not_a_draft(self):
        created = self.gmail.account_create_draft(compose())
        draft_id = created["draft"]["id"]
        self.google.touch(created["draft"]["messageId"])
        before = len(self.google.calls("PUT"))
        error = self.error_of(self.gmail.account_update_draft, compose("update_draft", message_id=draft_id,
            expected_state=created["expected_state"]))
        self.assertEqual((error.code, error.status), ("jmap_stateMismatch", 400))
        self.assertEqual(len(self.google.calls("PUT")), before)
        inbox = self.google.add_message(mail(), ("INBOX",))
        self.assertEqual(self.error_of(self.gmail.account_update_draft, compose("update_draft", message_id=inbox,
            expected_state="1")).code, "account_not_a_draft")
        self.assertEqual(self.error_of(self.gmail.account_update_draft, compose("update_draft", message_id="d-none",
            expected_state="1")).code, "not_found")

    def test_update_with_a_draft_id_gmail_answers_with_400_for_a_message_id(self):
        created = self.gmail.account_create_draft(compose())
        self.google.fail("GET", f"/drafts/{created['draft']['messageId']}", 400, {"error": {"errors": [{"reason": "invalidArgument"}]}})
        updated = self.gmail.account_update_draft(compose("update_draft", message_id=created["draft"]["messageId"],
            expected_state=created["expected_state"], subject="Changed"))
        self.assertEqual(updated["draft"]["id"], created["draft"]["id"])

    def test_find_draft_by_request_id(self):
        self.assertIsNone(self.gmail.account_find_draft("request-1"))
        created = self.gmail.account_create_draft(compose())
        found = self.gmail.account_find_draft("request-1")
        self.assertEqual((found["id"], found["draftId"]), (created["draft"]["messageId"], created["draft"]["id"]))
        self.assertTrue(found["keywords"]["$draft"])
        self.assertIsNone(self.gmail.account_find_draft("request-2"))
        self.assertIn("rfc822msgid:" + self.gmail.message_id_for("request-1").strip("<>"),
            [item.param("q") for item in self.google.calls("GET", "^/drafts$")])

    def test_find_draft_never_returns_a_wrong_draft_when_the_query_is_ignored(self):
        self.google.honour_draft_query = False
        self.gmail.account_create_draft(compose(request_id="other-request"))
        self.assertIsNone(self.gmail.account_find_draft("request-1"))
        self.gmail.account_create_draft(compose())
        self.assertEqual(self.gmail.account_find_draft("request-1")["draftId"][:2], "r-")

    def test_two_drafts_for_one_request_are_ambiguous(self):
        self.gmail.account_create_draft(compose())
        self.gmail.account_create_draft(compose())
        error = self.error_of(self.gmail.account_find_draft, "request-1")
        self.assertEqual((error.code, error.status), ("account_draft_ambiguous", 409))


if __name__ == "__main__":
    unittest.main()
