"""Gmail send and receipt reconciliation: ``drafts.send`` exactly once, never retried, proof from ``SENT``.

Offline: ``test_gmail_fake.FakeGoogle`` answers over an ``httpx.MockTransport``. All values are synthetic.
"""

import base64
import hashlib
import unittest

from engine_email.account import AccountAction
from engine_email.fastmail import ProviderError
from engine_email.gmail import Gmail
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle, mail

ACCOUNT = "g0123456789abcdef"


def send_action(request_id="request-1", **fields):
    base = {"request_id": request_id, "account_id": ACCOUNT, "action": "send", "identity_id": ADDRESS, "from_address": ADDRESS,
        "to": ["bob@example.test"], "subject": "Plan", "body": "Hello Bob"}
    return AccountAction.model_validate({**base, **fields})


def attachment(name, content, content_type="text/plain"):
    return {"filename": name, "content_type": content_type, "data_base64": base64.b64encode(content).decode(),
        "sha256": hashlib.sha256(content).hexdigest()}


class SendCase(unittest.TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        self.gmail = Gmail(ACCOUNT, ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(self.gmail.close)

    def error_of(self, call, *args, **kwargs):
        with self.assertRaises(ProviderError) as caught:
            call(*args, **kwargs)
        return caught.exception

    def drafted(self, **fields):
        act = send_action(**fields)
        return act, self.gmail.account_create_draft(act)["draft"]["id"]

    def sends(self):
        return self.google.calls("POST", "^/drafts/send$")

    def edit_draft(self, draft_id, change):
        message_id = self.google.drafts[draft_id]
        parsed = self.google.parsed(message_id)
        change(parsed)
        self.google.messages[message_id]["mime"] = parsed.as_bytes()


class SendTests(SendCase):
    def test_send_is_one_request_and_leaves_a_sent_message(self):
        act, draft_id = self.drafted(cc=["cc@example.test"], bcc=["bcc@example.test"], attachments=[attachment("a.txt", b"data")])
        result = self.gmail.account_send(draft_id, ADDRESS, action=act)
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.sends()[0].body, {"id": draft_id})
        sent = result["submission"]
        self.assertEqual(set(sent), {"emailId", "threadId", "labelIds", "undoStatus"})
        self.assertEqual((sent["labelIds"], sent["undoStatus"]), (["SENT"], "final"))
        self.assertEqual(self.google.messages[sent["emailId"]]["labels"], ["SENT"])
        self.assertNotIn(draft_id, self.google.drafts)

    def test_a_draft_cannot_be_sent_twice(self):
        act, draft_id = self.drafted()
        self.gmail.account_send(draft_id, ADDRESS, action=act)
        error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
        self.assertEqual(error.code, "not_found")
        self.assertFalse(error.uncertain)
        self.assertEqual(len(self.sends()), 1)

    def test_a_changed_draft_is_refused_before_anything_is_sent(self):
        def subject(parsed):
            del parsed["Subject"]
            parsed["Subject"] = "Another subject"

        def body(parsed):
            parsed.get_body(("plain",)).set_content("Changed words")

        def recipient(parsed):
            del parsed["To"]
            parsed["To"] = "mallory@example.test"

        def extra_cc(parsed):
            parsed["Cc"] = "extra@example.test"

        def no_bcc(parsed):
            del parsed["Bcc"]

        def sender_name(parsed):
            del parsed["From"]
            parsed["From"] = "Someone Else <owner@example.test>"

        def attachment_bytes(parsed):
            for part in parsed.iter_attachments():
                part.set_content(b"other bytes", maintype="text", subtype="plain", filename="a.txt")

        def no_attachment(parsed):
            parsed.set_content("Hello Bob")

        for name, change in (("subject", subject), ("body", body), ("recipient", recipient), ("extra cc", extra_cc),
                ("no bcc", no_bcc), ("sender name", sender_name), ("attachment bytes", attachment_bytes)):
            with self.subTest(change=name):
                act, draft_id = self.drafted(bcc=["bcc@example.test"], attachments=[attachment("a.txt", b"data")],
                    request_id="request-" + name.replace(" ", "-"))
                self.edit_draft(draft_id, change)
                error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
                self.assertEqual((error.code, error.status, error.uncertain), ("account_draft_content_changed", 409, False))
                self.assertIn(draft_id, self.google.drafts)
        act, draft_id = self.drafted(request_id="request-plain")
        self.edit_draft(draft_id, no_attachment)
        self.gmail.account_send(draft_id, ADDRESS, action=act)           # no attachment expected, none present: fine
        self.assertEqual(len(self.sends()), 1)

    def test_a_draft_with_the_wrong_number_of_attachments_is_refused(self):
        act, draft_id = self.drafted()
        self.edit_draft(draft_id, lambda parsed: parsed.add_attachment(b"extra", maintype="text", subtype="plain", filename="x.txt"))
        self.assertEqual(self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act).code, "account_draft_content_changed")
        self.assertEqual(self.sends(), [])

    def test_identity_and_draft_state_are_checked_first(self):
        act, draft_id = self.drafted()
        for identity in ("stranger@example.test", None):
            with self.subTest(identity=identity):
                self.assertEqual(self.error_of(self.gmail.account_send, draft_id, identity, action=act).code,
                    "account_sender_identity_denied")
        self.google.send_as.append({"sendAsEmail": "alias@example.test", "verificationStatus": "accepted"})
        self.assertEqual(self.error_of(self.gmail.account_send, draft_id, "alias@example.test", action=act).code,
            "account_sender_identity_denied")
        self.google.messages[self.google.drafts[draft_id]]["labels"] = ["INBOX"]
        self.assertEqual(self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act).code, "account_message_is_not_draft")
        self.assertEqual(self.error_of(self.gmail.account_send, "r-missing", ADDRESS, action=act).code, "not_found")
        self.assertEqual(self.error_of(self.gmail.account_send, "../x", ADDRESS, action=act).code, "invalid_account_message_id")
        self.assertEqual(self.sends(), [])

    def test_a_failure_that_may_have_reached_google_is_uncertain_and_never_repeated(self):
        for name, arrange in (
                ("5xx", lambda: self.google.fail("POST", "/drafts/send", 503)),
                ("500", lambda: self.google.fail("POST", "/drafts/send", 500, {"error": {"code": 500}})),
                ("connection lost", lambda: self.google.drop_connection("POST", "/drafts/send")),
                ("answer lost", lambda: self.google.lose_answer("POST", "/drafts/send")),
                ("not json", lambda: self.google.rules.append((("POST", "/drafts/send"), (200, ["list"], None)))),
                ("no id", lambda: self.google.rules.append((("POST", "/drafts/send"), (200, {"labelIds": ["SENT"]}, None))))):
            with self.subTest(failure=name):
                self.google.requests.clear()
                act, draft_id = self.drafted(request_id="request-" + name.replace(" ", "-"))
                arrange()
                error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
                self.assertTrue(error.uncertain, name)
                self.assertEqual(len(self.sends()), 1, name)

    def test_a_complete_refusal_from_google_is_not_uncertain(self):
        for status, reason, code in ((400, "invalidArgument", "invalid_request"), (403, "insufficientPermissions", "scope_missing"),
                (403, "accessNotConfigured", "gmail_api_not_enabled"), (429, "rateLimitExceeded", "rate_limited"),
                (404, "notFound", "not_found"), (403, "forbidden", "forbidden")):
            with self.subTest(status=status, reason=reason):
                self.google.requests.clear()
                act, draft_id = self.drafted(request_id=f"request-{status}-{reason}")
                self.google.fail("POST", "/drafts/send", status, {"error": {"code": status, "errors": [{"reason": reason}]}})
                error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
                self.assertEqual((error.code, error.uncertain), (code, False))
                self.assertEqual(len(self.sends()), 1)
                self.assertIn(draft_id, self.google.drafts)

    def test_a_401_on_the_send_itself_is_not_retried(self):
        act, draft_id = self.drafted()
        self.google.fail("POST", "/drafts/send", 401, times=2)
        error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
        self.assertEqual((error.code, error.status, error.uncertain), ("reconnect_required", 401, False))
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(len(self.google.token_requests), 1)

    def test_reads_before_the_send_may_refresh_an_expired_token(self):
        act, draft_id = self.drafted()
        self.google.revoke_access()
        self.gmail.account_send(draft_id, ADDRESS, action=act)
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(len(self.google.token_requests), 2)

    def test_error_text_carries_no_subject_address_or_body(self):
        act, draft_id = self.drafted(subject="Quarterly numbers", body="Secret body words")
        self.google.fail("POST", "/drafts/send", 400, {"error": {"code": 400, "message": "Bad To bob@example.test Quarterly numbers",
            "errors": [{"reason": "invalidArgument"}]}})
        error = self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act)
        text = " ".join([str(error), repr(vars(error))])
        for private in ("bob@example", "Quarterly", "Secret body", ADDRESS):
            self.assertNotIn(private, text)


class ReconcileTests(SendCase):
    def sent(self, **fields):
        act, draft_id = self.drafted(**fields)
        sent = self.gmail.account_send(draft_id, ADDRESS, action=act)["submission"]
        return act, draft_id, sent

    def test_a_draft_that_still_exists_was_not_sent(self):
        act, draft_id = self.drafted()
        self.assertIsNone(self.gmail.account_submission(draft_id, action=act))
        self.assertEqual(self.google.calls("GET", "^/messages$"), [])

    def test_a_sent_message_with_the_same_message_id_is_the_proof(self):
        act, draft_id, sent = self.sent(cc=["cc@example.test"], bcc=["bcc@example.test"])
        proof = self.gmail.account_submission(draft_id, action=act)
        self.assertEqual(proof, {"emailId": sent["emailId"], "threadId": sent["threadId"], "undoStatus": "final",
            "internetMessageId": self.gmail.message_id_for("request-1")})
        self.assertIn("rfc822msgid:", self.google.calls("GET", "^/messages$")[0].param("q"))
        self.assertEqual(self.google.calls("GET", "^/messages$")[0].params["labelIds"], ["SENT"])

    def test_a_lost_answer_is_resolved_by_the_sent_copy_without_sending_again(self):
        act, draft_id = self.drafted()
        self.google.lose_answer("POST", "/drafts/send")
        self.assertTrue(self.error_of(self.gmail.account_send, draft_id, ADDRESS, action=act).uncertain)
        proof = self.gmail.account_submission(draft_id, action=act)
        self.assertEqual(self.google.messages[proof["emailId"]]["labels"], ["SENT"])
        self.assertEqual(len(self.sends()), 1)

    def test_a_deleted_draft_with_nothing_sent_is_no_proof(self):
        act, draft_id = self.drafted()
        message_id = self.google.drafts.pop(draft_id)
        del self.google.messages[message_id]
        self.assertIsNone(self.gmail.account_submission(draft_id, action=act))

    def test_a_rewritten_message_id_is_found_by_the_request_header(self):
        self.google.rewrite_message_id = True
        act, draft_id, sent = self.sent()
        proof = self.gmail.account_submission(draft_id, action=act)
        self.assertEqual(proof["emailId"], sent["emailId"])
        self.assertEqual(proof["internetMessageId"], f"<rewritten-{sent['emailId']}@mail.example.test>")

    def test_a_rewritten_message_id_and_no_request_header_is_no_proof(self):
        self.google.rewrite_message_id = self.google.strip_custom_headers = True
        act, draft_id, _ = self.sent()
        self.assertIsNone(self.gmail.account_submission(draft_id, action=act))

    def test_an_older_look_alike_is_not_proof(self):
        act, draft_id = self.drafted()
        self.google.drafts.pop(draft_id)
        self.google.add_message(mail(sender=ADDRESS, to="bob@example.test", subject="Plan", message_id="<older@example.test>"), ("SENT",))
        self.assertIsNone(self.gmail.account_submission(draft_id, action=act))

    def test_a_proof_for_other_recipients_or_sender_is_an_error_not_a_proof(self):
        for name, change in (("recipient", lambda parsed: (parsed.__delitem__("To"), parsed.__setitem__("To", "mallory@example.test"))),
                ("cc", lambda parsed: parsed.__setitem__("Cc", "extra@example.test")),
                ("bcc", lambda parsed: (parsed.__delitem__("Bcc"), parsed.__setitem__("Bcc", "mallory@example.test"))),
                ("sender", lambda parsed: (parsed.__delitem__("From"), parsed.__setitem__("From", "mallory@example.test")))):
            with self.subTest(change=name):
                act, draft_id, sent = self.sent(request_id="request-" + name, bcc=["bcc@example.test"])
                parsed = self.google.parsed(sent["emailId"])
                change(parsed)
                self.google.messages[sent["emailId"]]["mime"] = parsed.as_bytes()
                error = self.error_of(self.gmail.account_submission, draft_id, action=act)
                self.assertEqual((error.code, error.status), ("account_submission_envelope_changed", 409))

    def test_a_sent_copy_without_a_bcc_header_still_proves_by_to_and_cc(self):
        act, draft_id, sent = self.sent(bcc=["bcc@example.test"])
        parsed = self.google.parsed(sent["emailId"])
        del parsed["Bcc"]
        self.google.messages[sent["emailId"]]["mime"] = parsed.as_bytes()
        self.assertEqual(self.gmail.account_submission(draft_id, action=act)["emailId"], sent["emailId"])

    def test_two_matching_sent_messages_are_ambiguous(self):
        act, draft_id, sent = self.sent()
        twin = self.google.messages[sent["emailId"]]
        self.google.add_message(twin["mime"], ("SENT",))
        error = self.error_of(self.gmail.account_submission, draft_id, action=act)
        self.assertEqual((error.code, error.status), ("account_submission_ambiguous", 409))

    def test_without_the_frozen_action_nothing_can_be_proven(self):
        act, draft_id, _ = self.sent()
        self.assertIsNone(self.gmail.account_submission(draft_id))

    def test_a_failing_lookup_raises_and_proves_nothing(self):
        act, draft_id, _ = self.sent()
        self.google.fail("GET", "/messages", 503)
        self.assertEqual(self.error_of(self.gmail.account_submission, draft_id, action=act).code, "unavailable")
        self.google.fail("GET", f"/drafts/{draft_id}", 503)
        self.assertEqual(self.error_of(self.gmail.account_submission, draft_id, action=act).code, "unavailable")


if __name__ == "__main__":
    unittest.main()
