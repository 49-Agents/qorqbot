"""Gmail provider reads: session, folders, identities, search, message, thread, attachment and the error mapping.

Offline: ``test_gmail_fake.FakeGoogle`` answers over an ``httpx.MockTransport``. All values are synthetic.
"""

import json
import unittest
from datetime import datetime, timezone

from engine_email.fastmail import Fastmail, ProviderError
from engine_email.gmail import Gmail
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle, mail

T0 = 1_772_445_600_000          # 2026-03-02T10:00:00Z in milliseconds


def epoch(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


class GmailCase(unittest.TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        self.gmail = Gmail("g0123456789abcdef", ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=self.google.transport)
        self.addCleanup(self.gmail.close)

    def error_of(self, call, *args, **kwargs):
        with self.assertRaises(ProviderError) as caught:
            call(*args, **kwargs)
        return caught.exception


class SessionAndFolderTests(GmailCase):
    def test_session_proves_the_account_once(self):
        session = self.gmail.session()
        self.assertEqual(session["accountId"], "g0123456789abcdef")
        self.assertEqual(self.gmail.account_id, "g0123456789abcdef")
        self.assertIn("accounts", session)
        self.gmail.session()
        self.assertEqual(len(self.google.calls("GET", "^/profile$")), 1)
        self.assertFalse(self.gmail.vacation_available())
        self.assertFalse(self.gmail.masked_email_available())

    def test_session_refuses_a_key_for_another_address(self):
        self.google.address = "someone.else@example.test"
        error = self.error_of(self.gmail.session)
        self.assertEqual((error.code, error.status), ("account_address_mismatch", 409))
        self.assertNotIn("someone.else", json.dumps(vars(error)))

    def test_session_reports_a_dead_key(self):
        self.google.token_error = (400, {"error": "invalid_grant"})
        self.assertEqual(self.error_of(self.gmail.session).code, "reconnect_required")

    def test_folder_catalog_lists_labels_and_one_virtual_archive(self):
        project = self.google.add_label("Projects/Alpha")
        self.google.add_label("zeta")
        catalog = self.gmail.account_folder_catalog()
        ids = [item["id"] for item in catalog["folders"]]
        self.assertEqual(ids[:9], ["INBOX", "ARCHIVE", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "IMPORTANT",
            "CATEGORY_PERSONAL"])
        self.assertEqual(ids[9:], [project, ids[-1]])
        self.assertNotIn("UNREAD", ids)
        self.assertNotIn("CHAT", ids)
        by_id = {item["id"]: item for item in catalog["folders"]}
        self.assertEqual(by_id["INBOX"]["role"], "inbox")
        self.assertEqual(by_id["ARCHIVE"]["role"], "archive")
        self.assertEqual(by_id["ARCHIVE"]["type"], "virtual")
        self.assertEqual((by_id["SPAM"]["role"], by_id["DRAFT"]["role"], by_id["STARRED"]["role"]), ("junk", "drafts", "flagged"))
        self.assertEqual(by_id[project]["name"], "Projects/Alpha")
        self.assertEqual(by_id[project]["type"], "user")
        self.assertTrue(by_id[project]["myRights"]["mayRename"] and by_id[project]["myRights"]["mayDelete"])
        self.assertFalse(by_id["INBOX"]["myRights"]["mayRename"])
        self.assertFalse(by_id["SENT"]["myRights"]["mayAddItems"])
        self.assertEqual(self.gmail.account_folders(), catalog["folders"])

    def test_folder_state_changes_with_the_label_list(self):
        before = self.gmail.account_folder_catalog()["state"]
        self.assertEqual(self.gmail.account_folder_catalog()["state"], before)
        label = self.google.add_label("new")
        after = self.gmail.account_folder_catalog()["state"]
        self.assertNotEqual(after, before)
        self.google.labels[label] = ("renamed", "user")
        self.assertNotEqual(self.gmail.account_folder_catalog()["state"], after)
        self.assertEqual(len(before), 64)

    def test_identities_primary_first_unverified_left_out(self):
        self.google.send_as = [
            {"sendAsEmail": "alias@example.test", "displayName": "Alias", "verificationStatus": "accepted"},
            {"sendAsEmail": "pending@example.test", "verificationStatus": "pending"},
            {"sendAsEmail": "reply@example.test", "replyToAddress": "elsewhere@example.test", "verificationStatus": "accepted"},
            {"sendAsEmail": ADDRESS, "displayName": "Owner", "isPrimary": True, "isDefault": True}]
        found = self.gmail.account_identities()
        self.assertEqual([item["email"] for item in found], [ADDRESS, "alias@example.test", "reply@example.test"])
        self.assertEqual(found[0], {"id": ADDRESS, "name": "Owner", "email": ADDRESS, "replyTo": None, "bcc": None,
            "isPrimary": True, "isDefault": True})
        self.assertFalse(found[1]["isPrimary"])
        self.assertTrue(found[2]["replyTo"])
        self.assertIsNone(found[2]["bcc"])
        for item in found:
            self.assertEqual({"id", "name", "email", "replyTo", "bcc"}, set(item) & {"id", "name", "email", "replyTo", "bcc"})

    def test_without_a_flagged_default_the_primary_is_the_default(self):
        self.google.send_as = [{"sendAsEmail": ADDRESS, "isPrimary": True}]
        self.assertTrue(self.gmail.account_identities()[0]["isDefault"])


class SearchTests(GmailCase):
    def populate(self, count):
        return [self.google.add_message(mail(subject=f"S{number}"), internal=T0 + number * 1000) for number in range(count)]

    def listed(self):
        return self.google.calls("GET", r"^/messages$")[-1]

    def test_results_are_ids_newest_first_in_the_fastmail_shape(self):
        ids = self.populate(12)
        result = self.gmail.account_search({}, limit=5, position=7)
        self.assertEqual(result["ids"], list(reversed(ids))[7:12])
        self.assertEqual(set(result), {"ids", "position", "total", "query_state"})
        self.assertEqual((result["position"], result["total"], result["query_state"]), (7, 12, None))
        middle = self.gmail.account_search({}, limit=5, position=3)
        self.assertEqual(middle["ids"], list(reversed(ids))[3:8])
        self.assertEqual((middle["total"], middle["total_estimated"]), (12, True))

    def test_total_is_exact_when_the_list_ends_and_estimated_otherwise(self):
        self.populate(30)
        first = self.gmail.account_search({}, limit=10, position=0)
        self.assertTrue(first["total_estimated"])
        self.assertGreaterEqual(first["total"], 11)
        last = self.gmail.account_search({}, limit=10, position=25)
        self.assertEqual((len(last["ids"]), last["total"]), (5, 30))
        self.assertNotIn("total_estimated", last)
        beyond = self.gmail.account_search({}, limit=10, position=50)
        self.assertEqual((beyond["ids"], beyond["total"]), ([], 30))

    def test_deep_positions_page_through_several_answers(self):
        ids = self.populate(620)
        result = self.gmail.account_search({}, limit=100, position=450)
        self.assertEqual(result["ids"], list(reversed(ids))[450:550])
        self.assertEqual(result["total"], 620)
        self.assertTrue(result["total_estimated"])
        self.assertGreaterEqual(len(self.google.calls("GET", r"^/messages$")), 2)
        beyond = self.gmail.account_search({}, limit=10, position=700)
        self.assertEqual((beyond["ids"], beyond["total"]), ([], 620))

    def test_parameters_become_gmail_search_terms(self):
        self.gmail.account_search({"q": "invoice", "from": "bob@example.test", "to": "Bob Smith",
            "subject": 'two words "x"', "after": "2026-01-01T00:00:00Z", "before": "2026-02-01"})
        call = self.listed()
        self.assertEqual(call.param("q"), 'invoice from:bob@example.test to:"Bob Smith" subject:"two words x" '
            f'after:{epoch("2026-01-01T00:00:00")} before:{epoch("2026-02-01T00:00:00")}')
        self.assertEqual(call.param("maxResults"), "50")
        self.assertNotIn("labelIds", call.params)

    def test_folder_and_keyword_filters(self):
        label = self.google.add_label("tag")
        self.gmail.account_search({"in_mailbox": "INBOX", "has_keyword": label})
        self.assertEqual(self.listed().params["labelIds"], ["INBOX", label])
        self.assertNotIn("includeSpamTrash", self.listed().params)
        self.gmail.account_search({"in_mailbox": "TRASH"})
        self.assertEqual(self.listed().param("includeSpamTrash"), "true")
        self.gmail.account_search({"in_mailbox": "ARCHIVE"})
        self.assertIn("-in:inbox", self.listed().param("q"))
        self.assertNotIn("labelIds", self.listed().params)
        self.gmail.account_search({"has_keyword": "$seen"})
        self.assertEqual(self.listed().param("q"), "-is:unread")
        self.gmail.account_search({"has_keyword": "$flagged"})
        self.assertEqual(self.listed().params["labelIds"], ["STARRED"])
        self.gmail.account_search({"has_keyword": "$draft"})
        self.assertEqual(self.listed().params["labelIds"], ["DRAFT"])

    def test_unusable_filters_are_refused_before_any_request(self):
        for params, code in (({"has_keyword": "$answered"}, "not_supported"), ({"in_mailbox": "a/b"}, "invalid_account_search_folder"),
                ({"after": "yesterday"}, "invalid_account_search_date"), ({"has_keyword": "a b"}, "invalid_account_search_keyword")):
            with self.subTest(params=params):
                self.assertEqual(self.error_of(self.gmail.account_search, params).code, code)
        for kwargs in ({"limit": 0}, {"limit": 101}, {"position": -1}, {"position": 10_001}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.error_of(self.gmail.account_search, {}, **kwargs).code, "invalid_account_search_page")
        self.assertEqual(self.google.requests, [])

    def test_trash_and_spam_stay_out_of_an_ordinary_search(self):
        inbox = self.google.add_message(mail(), ("INBOX",))
        trashed = self.google.add_message(mail(), ("TRASH",))
        self.assertEqual(self.gmail.account_search({})["ids"], [inbox])
        self.assertEqual(self.gmail.account_search({"in_mailbox": "TRASH"})["ids"], [trashed])

    def test_correspondent_is_mail_from_or_to_the_address_without_drafts_trash_and_spam(self):
        received = self.google.add_message(mail(sender="an@example.test"), internal=T0)
        copied = self.google.add_message(mail(sender=ADDRESS, to="other@example.test", cc="an@example.test"), ("SENT",),
            internal=T0 + 1000)
        for label in ("DRAFT", "TRASH", "SPAM"):
            self.google.add_message(mail(sender="an@example.test"), (label,), internal=T0 + 9000)
        self.google.add_message(mail(sender="else@example.test"), internal=T0 + 9000)
        self.google.add_message(mail(sender="third@example.test", to=ADDRESS + ", an@example.test"), internal=T0 + 9000)
        result = self.gmail.account_search({"correspondent": "an@example.test", "after": "2026-01-01T00:00:00Z"})
        self.assertEqual(result["ids"], [copied, received])


class MessageTests(GmailCase):
    def full_mail(self):
        return mail(sender="Zoë <zoe@example.test>", to="Owner <owner@example.test>, other@example.test", cc="cc@example.test",
            subject="Grüße ✓", body="plain words", html="<p>html words</p>", message_id="<abc@example.test>",
            headers={"References": "<r1@example.test> <r2@example.test>", "In-Reply-To": "<r2@example.test>",
                "X-Qorqut-Request": "request-1"}, attachments=[("a.txt", "text/plain", b"data"), ("b.bin", "application/octet-stream", b"\x00\x01")])

    def test_message_has_the_shape_the_tools_read(self):
        message_id = self.google.add_message(self.full_mail(), ("INBOX", "UNREAD", "STARRED"), internal=T0)
        result = self.gmail.account_message(message_id)
        message = result["message"]
        self.assertEqual(result["expected_state"], str(self.google.messages[message_id]["history"]))
        self.assertEqual(message["id"], message_id)
        self.assertEqual(message["conversationId"], self.google.messages[message_id]["thread"])
        self.assertEqual(message["subject"], "Grüße ✓")
        self.assertEqual(message["from"], {"emailAddress": {"address": "zoe@example.test", "name": "Zoë"}})
        self.assertEqual([item["emailAddress"]["address"] for item in message["toRecipients"]],
            ["owner@example.test", "other@example.test"])
        self.assertEqual(message["toRecipients"][0]["emailAddress"]["name"], "Owner")
        self.assertEqual([item["emailAddress"]["address"] for item in message["ccRecipients"]], ["cc@example.test"])
        self.assertEqual(message["bccRecipients"], [])
        self.assertEqual(message["body"], {"contentType": "Text", "content": "plain words\n"})
        self.assertFalse(message["bodyTruncated"])
        self.assertEqual(message["internetMessageId"], "<abc@example.test>")
        self.assertEqual(message["references"], ["r1@example.test", "r2@example.test"])
        self.assertEqual(message["inReplyTo"], ["r2@example.test"])
        self.assertEqual(message["requestId"], "request-1")
        self.assertEqual((message["receivedDateTime"], message["sentDateTime"]), ("2026-03-02T10:00:00Z", "2026-03-02T10:00:00Z"))
        self.assertEqual(message["keywords"], {"$flagged": True})
        self.assertFalse(message["isRead"])
        self.assertFalse(message["isDraft"])
        self.assertEqual(message["mailboxIds"], {"INBOX": True, "STARRED": True})
        self.assertTrue(message["hasAttachments"])
        self.assertEqual([(item["id"], item["name"], item["contentType"], item["size"], item["isInline"])
            for item in message["attachments"]],
            [("1", "a.txt", "text/plain", 4, False), ("2", "b.bin", "application/octet-stream", 2, False)])
        self.assertIsNone(message["webLink"])

    def test_message_shape_equals_fastmails_for_the_same_data(self):
        message_id = self.google.add_message(self.full_mail(), ("INBOX",), internal=T0)
        raw = self.gmail.account_raw(message_id)
        self.assertEqual(Gmail.normalize(raw), Fastmail.normalize(raw))
        self.assertEqual(Gmail.normalize(raw), self.gmail.account_message(message_id)["message"])

    def test_state_labels_become_keywords_and_mailboxes(self):
        label = self.google.add_label("tag")
        read = self.google.add_message(mail(), ("INBOX", label))
        archived = self.google.add_message(mail(), ())
        draft = self.google.add_message(mail(), ("DRAFT",))
        one = self.gmail.account_message(read)["message"]
        self.assertEqual((one["keywords"], one["isRead"], one["mailboxIds"]), ({"$seen": True, label: True}, True,
            {"INBOX": True, label: True}))
        two = self.gmail.account_message(archived)["message"]
        self.assertEqual(two["mailboxIds"], {"ARCHIVE": True})
        three = self.gmail.account_message(draft)["message"]
        self.assertTrue(three["isDraft"])
        self.assertEqual(three["mailboxIds"], {"DRAFT": True})

    def test_html_only_mail_is_labelled_html(self):
        html = mail()
        html.clear_content()
        html.set_content("<p>only html</p>", subtype="html")
        message = self.gmail.account_message(self.google.add_message(html))["message"]
        self.assertEqual(message["body"], {"contentType": "HTML", "content": "<p>only html</p>\n"})

    def test_charset_is_honoured_and_a_bad_one_is_flagged(self):
        latin = mail()
        latin.clear_content()
        latin.set_content("café", charset="iso-8859-1")
        message = self.gmail.account_message(self.google.add_message(latin))["message"]
        self.assertEqual(message["body"]["content"].strip(), "café")
        broken = {"id": "m1", "threadId": "t1", "labelIds": ["INBOX"], "payload": {"partId": "", "mimeType": "text/plain",
            "headers": [{"name": "Content-Type", "value": "text/plain; charset=utf-8"}],
            "body": {"size": 2, "data": "_-8"}}}
        raw = self.gmail._jmap_like(broken)
        self.assertTrue(Gmail.normalize(raw)["bodyTruncated"])

    def test_a_long_body_is_cut_and_marked(self):
        message = self.gmail.account_message(self.google.add_message(mail(body="x" * 200_000)))["message"]
        self.assertTrue(message["bodyTruncated"])
        self.assertLessEqual(len(message["body"]["content"].encode()), 128 * 1024)

    def test_a_body_too_large_for_the_answer_is_read_through_the_attachment_call(self):
        self.google.attachments["big"] = b"large body " * 10
        raw = self.gmail._jmap_like({"id": "m1", "threadId": "t1", "labelIds": ["INBOX"], "payload": {"partId": "",
            "mimeType": "text/plain", "headers": [], "body": {"attachmentId": "big", "size": 110}}})
        self.assertTrue(Gmail.normalize(raw)["body"]["content"].startswith("large body"))
        huge = self.gmail._jmap_like({"id": "m1", "threadId": "t1", "labelIds": [], "payload": {"partId": "",
            "mimeType": "text/plain", "headers": [], "body": {"attachmentId": "big", "size": 5_000_000}}})
        self.assertTrue(Gmail.normalize(huge)["bodyTruncated"])

    def test_without_body_only_the_headers_are_read_from_google(self):
        message_id = self.google.add_message(self.full_mail(), ("INBOX",), internal=T0)
        message = self.gmail.account_message(message_id, body=False)["message"]
        self.assertEqual(self.google.calls("GET", "^/messages/")[-1].param("format"), "metadata")
        self.assertEqual((message["body"]["content"], message["attachments"]), ("", []))
        self.assertEqual(message["receivedDateTime"], "2026-03-02T10:00:00Z")
        self.assertEqual(message["from"]["emailAddress"]["address"], "zoe@example.test")

    def test_raw_metadata_keeps_attachments_and_drops_bodies(self):
        message_id = self.google.add_message(self.full_mail())
        raw = self.gmail.account_raw(message_id, metadata=True)
        self.assertEqual(raw["bodyValues"], {})
        self.assertEqual([item["partId"] for item in raw["attachments"]], ["1", "2"])
        self.assertEqual({"id", "mailboxIds", "keywords", "attachments"} - set(raw), set())

    def test_unreadable_dates_and_headers_do_not_break_a_read(self):
        odd = mail(date="not a date", subject="=?utf-8?q?bad?=", headers={"References": "garbage"})
        message = self.gmail.account_message(self.google.add_message(odd))["message"]
        self.assertIsNone(message["sentDateTime"])
        self.assertEqual(message["references"], [])

    def test_missing_and_malformed_ids(self):
        self.assertEqual(self.error_of(self.gmail.account_message, "m-missing").code, "not_found")
        self.assertEqual(self.error_of(self.gmail.account_message, "../x").code, "invalid_account_message_id")
        self.assertEqual(self.error_of(self.gmail.account_raw, "").code, "invalid_account_message_id")

    def test_thread_pages(self):
        ids = [self.google.add_message(mail(subject=f"R{number}"), thread="t-one") for number in range(5)]
        self.google.add_message(mail(), thread="t-two")
        result = self.gmail.account_thread("t-one", limit=2, position=1)
        self.assertEqual(result, {"id": "t-one", "emailIds": ids[1:3], "position": 1, "total": 5, "has_more": True})
        self.assertFalse(self.gmail.account_thread("t-one", limit=10)["has_more"])
        self.assertEqual(self.error_of(self.gmail.account_thread, "t-none").code, "not_found")
        self.assertEqual(self.error_of(self.gmail.account_thread, "t-one", limit=0).code, "invalid_account_thread_page")

    def test_attachment_by_part_id(self):
        message_id = self.google.add_message(self.full_mail())
        self.assertEqual(self.gmail.account_attachment(message_id, "1"), b"data")
        self.assertEqual(self.gmail.account_attachment(message_id, "2"), b"\x00\x01")
        for part in ("0", "0.0", "7", "root"):
            with self.subTest(part=part):
                self.assertEqual(self.error_of(self.gmail.account_attachment, message_id, part).code, "account_attachment_not_found")
        self.assertEqual(self.error_of(self.gmail.account_attachment, message_id, "../1").code, "invalid_account_attachment_id")

    def test_a_small_attachment_carried_inline_in_the_answer(self):
        raw = {"id": "m1", "threadId": "t1", "labelIds": [], "payload": {"partId": "", "mimeType": "multipart/mixed", "headers": [],
            "parts": [{"partId": "0", "mimeType": "text/plain", "filename": "n.txt", "headers": [],
                "body": {"size": 3, "data": "YWJj"}}]}}
        self.assertEqual(self.gmail._attachment_bytes(raw, "0"), b"abc")


class ErrorMappingTests(GmailCase):
    def google_error(self, status, reason, **extra):
        return {"error": {"code": status, "message": "Detail naming " + ADDRESS + " and subject Quarterly plan",
            "errors": [{"reason": reason}], **extra}}

    def test_google_answers_become_fixed_codes(self):
        cases = ((403, "accessNotConfigured", "gmail_api_not_enabled", 403), (403, "insufficientPermissions", "scope_missing", 403),
            (403, "rateLimitExceeded", "rate_limited", 429), (403, "userRateLimitExceeded", "rate_limited", 429),
            (429, "tooMany", "rate_limited", 429), (404, "notFound", "not_found", 404), (500, "backendError", "unavailable", 503),
            (503, "backendError", "unavailable", 503), (400, "invalidArgument", "invalid_request", 400),
            (403, "forbidden", "forbidden", 403), (409, "duplicate", "conflict", 409), (418, "teapot", "request_rejected", 418),
            (401, "authError", "reconnect_required", 401))
        for status, reason, code, shown in cases:
            with self.subTest(status=status, reason=reason):
                self.google.fail("GET", "/labels", status, self.google_error(status, reason), times=2)
                error = self.error_of(self.gmail.account_folders)
                self.assertEqual((error.code, error.status), (code, shown))
                self.assertFalse(error.uncertain)
                self.assertEqual(error.detail, {"type": reason})
                text = " ".join([str(error), repr(vars(error))])
                self.assertNotIn(ADDRESS, text)
                self.assertNotIn("Quarterly", text)
                self.google.rules.clear()

    def test_error_details_in_the_newer_form(self):
        for reason, code in (("SERVICE_DISABLED", "gmail_api_not_enabled"), ("ACCESS_TOKEN_SCOPE_INSUFFICIENT", "scope_missing")):
            with self.subTest(reason=reason):
                self.google.fail("GET", "/labels", 403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                    "details": [{"@type": "type.example/ErrorInfo", "reason": reason}]}})
                self.assertEqual(self.error_of(self.gmail.account_folders).code, code)

    def test_retry_after_is_kept_and_bounded(self):
        self.google.fail("GET", "/labels", 429, headers={"Retry-After": "7"})
        self.assertEqual(self.error_of(self.gmail.account_folders).retry_after, 7)
        self.google.fail("GET", "/labels", 429, headers={"Retry-After": "999999"})
        self.assertEqual(self.error_of(self.gmail.account_folders).retry_after, 3600)

    def test_network_failure_and_unreadable_answers_are_unavailable_or_invalid(self):
        self.google.drop_connection("GET", "/labels")
        error = self.error_of(self.gmail.account_folders)
        self.assertEqual((error.code, error.status, error.uncertain), ("unavailable", 503, False))
        self.google.fail("GET", "/labels", 502, {"html": "<h1>bad gateway</h1>"})
        self.assertEqual(self.error_of(self.gmail.account_folders).code, "unavailable")
        self.google.rules.append((("GET", "/labels"), (200, ["not", "an", "object"], None)))
        self.assertEqual(self.error_of(self.gmail.account_folders).code, "invalid_gmail_response")

    def test_a_catalog_with_an_odd_label_is_refused(self):
        self.google.rules.append((("GET", "/labels"), (200, {"labels": [{"name": "no id"}]}, None)))
        self.assertEqual(self.error_of(self.gmail.account_folders).code, "invalid_account_folder_catalog")


if __name__ == "__main__":
    unittest.main()
