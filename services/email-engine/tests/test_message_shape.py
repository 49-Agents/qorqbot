"""Public message format shared by the account adapters, checked against literal expectations."""
import unittest
from unittest.mock import patch

from engine_email import fastmail, gmail


ADAPTERS = ((fastmail, fastmail.Fastmail), (gmail, gmail.Gmail))
REQUIRED = {"id": "m", "threadId": "t", "mailboxIds": {"inbox": True}}


class MessageShapeTests(unittest.TestCase):
    def test_minimal_message(self):
        expected = {
            "id": "m", "conversationId": "t", "mailboxIds": {"inbox": True},
            "subject": "", "from": {"emailAddress": {"address": "", "name": ""}},
            "toRecipients": [], "ccRecipients": [], "bccRecipients": [], "replyTo": [],
            "body": {"contentType": "HTML", "content": ""}, "bodyTruncated": False,
            "keywords": {}, "requestId": None, "isDraft": False, "isRead": False,
            "hasAttachments": False, "attachments": [], "internetMessageId": None,
            "references": [], "inReplyTo": [], "receivedDateTime": None,
            "sentDateTime": None, "webLink": None,
        }
        for _, adapter in ADAPTERS:
            with self.subTest(adapter=adapter.__name__):
                self.assertEqual(adapter.normalize(REQUIRED), expected)

    def test_text_parts_attachments_and_first_raw_message_id(self):
        raw = {**REQUIRED, "textBody": [{"partId": "t1"}, {"partId": "t2"}],
            "htmlBody": [{"partId": "html"}], "bodyValues": {"t1": {"value": "plain"}},
            "attachments": [{"blobId": "1"}, {"blobId": "2", "name": "a.png",
                "type": "image/png", "size": 20, "disposition": "inline"}],
            "messageId": ["<<not a valid ID>>", "ignored@example.test"],
            "keywords": {"$seen": True, "$draft": True}, "header:X-Qorqut-Request:asText": "trace-1"}
        for module, adapter in ADAPTERS:
            with self.subTest(adapter=adapter.__name__):
                message = adapter.normalize(raw)
                self.assertEqual(message["body"], {"contentType": "Text", "content": "plain\n"})
                self.assertTrue(message["bodyTruncated"])
                self.assertEqual(message["attachments"], [
                    {"id": "1", "name": "attachment", "contentType": "application/octet-stream", "size": 0, "isInline": False},
                    {"id": "2", "name": "a.png", "contentType": "image/png", "size": 20, "isInline": True}])
                self.assertEqual((message["requestId"], message["isDraft"], message["isRead"]), ("trace-1", True, True))
                self.assertEqual(message["internetMessageId"], "<not a valid ID>")
                self.assertIsNone(module.internet_message_id(raw["messageId"][0]))

    def test_recipient_and_reference_order_and_timestamps_are_preserved(self):
        raw = {**REQUIRED,
            "from": [{"email": "author@example.test", "name": "Author"}, {"email": "ignored@example.test"}],
            "to": [{"email": "z@example.test", "name": "Z"}, {"email": "a@example.test"}],
            "cc": [{"email": "cc2@example.test"}, {"email": "cc1@example.test"}],
            "bcc": [{"email": "b2@example.test"}, {"email": "b1@example.test"}],
            "replyTo": [{"email": "r2@example.test"}, {"email": "r1@example.test"}],
            "references": ["r2@example.test", "r1@example.test"], "inReplyTo": ["parent", "sibling"],
            "receivedAt": "2026-12-11T13:30:00+01:00", "sentAt": "2026-12-11T12:29:00.100Z"}
        for _, adapter in ADAPTERS:
            with self.subTest(adapter=adapter.__name__):
                msg = adapter.normalize(raw)
                self.assertEqual(msg["from"], {"emailAddress": {"address": "author@example.test", "name": "Author"}})
                for key, expected in (
                    ("toRecipients", [("z@example.test", "Z"), ("a@example.test", "")]),
                    ("ccRecipients", [("cc2@example.test", ""), ("cc1@example.test", "")]),
                    ("bccRecipients", [("b2@example.test", ""), ("b1@example.test", "")]),
                    ("replyTo", [("r2@example.test", ""), ("r1@example.test", "")]),
                ):
                    self.assertEqual([(row["emailAddress"]["address"], row["emailAddress"]["name"])
                        for row in msg[key]], expected)
                self.assertEqual(msg["references"], ["r2@example.test", "r1@example.test"])
                self.assertEqual(msg["inReplyTo"], ["parent", "sibling"])
                self.assertEqual((msg["receivedDateTime"], msg["sentDateTime"]),
                    ("2026-12-11T13:30:00+01:00", "2026-12-11T12:29:00.100Z"))

    def test_html_only_and_incomplete_body_values(self):
        for _, adapter in ADAPTERS:
            for flag in ("isTruncated", "isEncodingProblem"):
                with self.subTest(adapter=adapter.__name__, flag=flag):
                    raw = {**REQUIRED, "textBody": [], "htmlBody": [{"partId": "1"}],
                        "bodyValues": {"1": {"value": "<p>part</p>", flag: True}}}
                    message = adapter.normalize(raw)
                    self.assertEqual(message["body"], {"contentType": "HTML", "content": "<p>part</p>"})
                    self.assertTrue(message["bodyTruncated"])

    def test_missing_required_keys(self):
        cases = [({k: v for k, v in REQUIRED.items() if k != field}, field) for field in REQUIRED]
        cases.extend([({**REQUIRED, "textBody": [{}]}, "partId"), ({**REQUIRED, "attachments": [{}]}, "blobId")])
        for _, adapter in ADAPTERS:
            for raw, field in cases:
                with self.subTest(adapter=adapter.__name__, missing=field):
                    with self.assertRaises(KeyError) as error:
                        adapter.normalize(raw)
                    self.assertEqual(error.exception.args, (field,))

    def test_strict_id_parser_from_each_provider_module(self):
        cases = [(None, None), (5, None), ("", None), ("not-a-mailbox", None),
            ("bad space@example.test", None), ("a@@example.test", None), ("<<a@example.test>>", None),
            ("  <a@example.test>\t", "<a@example.test>"), ("A@Example.TEST", "<A@Example.TEST>")]
        for module, _ in ADAPTERS:
            for value, expected in cases:
                with self.subTest(module=module.__name__, value=value):
                    self.assertEqual(module.internet_message_id(value), expected)

    def test_request_header_stays_local_to_each_provider_module(self):
        raw = {**REQUIRED, "header:X-Qorqut-Request:asText": "original", "test-header": "replacement"}
        for module, adapter in ADAPTERS:
            with self.subTest(adapter=adapter.__name__):
                self.assertEqual(module.REQUEST_HEADER, "header:X-Qorqut-Request:asText")
                with patch.object(module, "REQUEST_HEADER", "test-header"):
                    self.assertEqual(adapter.normalize(raw)["requestId"], "replacement")
                    other = gmail.Gmail if adapter is fastmail.Fastmail else fastmail.Fastmail
                    self.assertEqual(other.normalize(raw)["requestId"], "original")
