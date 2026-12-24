"""The Gmail tools' engine client: the account routes it calls, the one refusal while not connected, and fixed error text."""
import unittest

import sys
from pathlib import Path as _Path

# The Google extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not
# installed in the test environment.
sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_operations.contracts import DomainError

from qorqut_google.gmail.client import ENGINE_ERRORS, NOT_CONNECTED, GmailClient, action_digest

from test_google_gmail_support import ACCOUNT, CAPABILITIES, FakeEngine, FakeHost, digest_of, message, path


def client(engine=None, **host):
    engine = engine if engine is not None else FakeEngine()
    return GmailClient(FakeHost(engine, **host)), engine


class RouteTests(unittest.TestCase):
    def test_every_read_goes_to_the_connected_accounts_route(self):
        engine = FakeEngine({("GET", path("metadata")): CAPABILITIES, ("GET", path("folders")): {"state": "f1", "folders": []},
                             ("GET", path("identities")): {"identities": []}, ("GET", path("messages")): {"ids": []},
                             ("GET", path("messages/a%2Fb")): message("a/b"), ("GET", path("threads/t1")): {"id": "t1"}})
        gmail, _ = client(engine)

        gmail.capabilities(), gmail.folders(), gmail.identities()
        gmail.search({"q": "invoice", "limit": 5})
        gmail.message("a/b")
        gmail.thread("t1", position=2, limit=10)
        gmail.thread("t1")

        self.assertEqual([(method, route) for method, route, _, _ in engine.calls],
                         [("GET", path("metadata")), ("GET", path("folders")), ("GET", path("identities")), ("GET", path("messages")),
                          ("GET", path("messages/a%2Fb")), ("GET", path("threads/t1")), ("GET", path("threads/t1"))])
        self.assertEqual(engine.calls[3][2], {"q": "invoice", "limit": 5})
        self.assertEqual(engine.calls[5][2], {"position": 2, "limit": 10})
        self.assertIsNone(engine.calls[6][2])

    def test_an_attachment_range_is_read_as_bytes_with_its_range_headers(self):
        chunk = {"content": b"abc", "headers": {"X-Attachment-Total": "3", "X-Attachment-Offset": "0"}}
        gmail, engine = client(FakeEngine(binary=chunk))

        self.assertEqual(gmail.attachment("att/1", "m1", offset=0, limit=10), chunk)
        self.assertEqual(engine.calls, [("GET", path("attachments/att%2F1"), {"message_id": "m1", "offset": 0, "limit": 10}, None)])

    def test_an_attachment_the_engine_refuses_is_translated_like_every_other_refusal(self):
        gmail, _ = client(FakeEngine(binary=DomainError("reconnect_required", "token abc")))

        with self.assertRaises(DomainError) as raised:
            gmail.attachment("a", "m")
        self.assertEqual(raised.exception.code, "google_reconnect_required")
        self.assertNotIn("abc", raised.exception.message)

    def test_an_attachment_answer_without_bytes_and_headers_is_refused(self):
        for answer in (None, {"content": "text", "headers": {}}, {"content": b"x"}, {"headers": {}}):
            gmail, _ = client(FakeEngine(binary=answer))

            with self.assertRaises(DomainError) as raised:
                gmail.attachment("a", "m")
            self.assertEqual(raised.exception.code, "external_result_invalid")

    def test_a_mutation_posts_one_body_whose_digest_the_engine_would_echo(self):
        receipt = {"request_id": "r1", "state": "completed"}
        gmail, engine = client(FakeEngine({("POST", path("actions")): receipt}))
        payload = {"account_id": ACCOUNT, "message_id": "m1", "seen": True, "expected_state": "s1"}

        self.assertEqual(gmail.mutation("r1", "message_update", payload), receipt)

        (method, route, params, body), = engine.calls
        self.assertEqual((method, route, params), ("POST", path("actions"), None))
        self.assertEqual(body, {**payload, "request_id": "r1", "action": "message_update"})
        self.assertEqual(action_digest("r1", "message_update", payload), digest_of(body))

    def test_a_receipt_is_read_by_request_id_and_a_missing_one_is_none(self):
        gmail, engine = client(FakeEngine({("GET", path("actions/r1")): {"state": "completed"},
                                           ("GET", path("actions/r2")): DomainError("operation_not_found", "x")}))

        self.assertEqual(gmail.receipt("r1"), {"state": "completed"})
        self.assertIsNone(gmail.receipt("r2"))

    def test_a_missing_message_is_a_fixed_not_found(self):
        gmail, _ = client(FakeEngine({("GET", path("messages/m9")): DomainError("not_found", "x")}))

        with self.assertRaises(DomainError) as raised:
            gmail.message("m9")
        self.assertEqual(raised.exception.code, "not_found")
        self.assertEqual(raised.exception.message, "The provider message no longer exists")


class NotConnectedTests(unittest.TestCase):
    def test_every_call_refuses_with_the_one_fixed_message_and_never_reaches_the_engine(self):
        gmail, engine = client(connection=None)
        calls = [gmail.capabilities, gmail.folders, gmail.identities, lambda: gmail.search({}), lambda: gmail.message("m"),
                 lambda: gmail.thread("t"), lambda: gmail.attachment("a", "m"), lambda: gmail.mutation("r", "send", {}),
                 lambda: gmail.receipt("r"), gmail.account_id]

        for call in calls:
            with self.assertRaises(DomainError) as raised:
                call()
            self.assertEqual((raised.exception.code, raised.exception.message), ("operation_unavailable", NOT_CONNECTED))
        self.assertEqual(engine.calls, [])
        self.assertIn("google_setup", NOT_CONNECTED)

    def test_a_connection_record_without_an_engine_account_id_counts_as_not_connected(self):
        gmail, _ = client(connection={"email": "owner@example.com"})

        self.assertIsNone(gmail.connection())


class ErrorTests(unittest.TestCase):
    def test_engine_codes_become_this_extensions_fixed_codes_with_fixed_text(self):
        for engine_code, (code, message_text, retryable) in ENGINE_ERRORS.items():
            gmail, _ = client(FakeEngine({("GET", path("folders")): DomainError(engine_code, "secret@example.com wrote this")}))

            with self.assertRaises(DomainError) as raised:
                gmail.folders()
            error = raised.exception
            self.assertEqual((error.code, error.message, error.retryable), (code, message_text, retryable), engine_code)
            self.assertNotIn("secret", error.message)

    def test_an_unknown_engine_code_passes_through_unchanged(self):
        original = DomainError("operation_unavailable", "engine down", retryable=True)
        gmail, _ = client(FakeEngine({("GET", path("folders")): original}))

        with self.assertRaises(DomainError) as raised:
            gmail.folders()
        self.assertIs(raised.exception, original)

    def test_an_engine_that_does_not_hold_the_account_yet_is_a_retryable_unavailable(self):
        gmail, _ = client(FakeEngine({("GET", path("folders")): DomainError("account_not_found", "no such account")}))

        with self.assertRaises(DomainError) as raised:
            gmail.folders()
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("operation_unavailable", True))

    def test_reconnect_text_names_the_tool_that_fixes_it(self):
        self.assertIn("google_setup", ENGINE_ERRORS["reconnect_required"][1])
        self.assertIn("google_setup", ENGINE_ERRORS["gmail_api_not_enabled"][1])
        self.assertIn("google_setup", ENGINE_ERRORS["scope_missing"][1])

    def test_a_result_that_is_not_an_object_is_refused(self):
        gmail, _ = client(FakeEngine({("GET", path("folders")): ["not", "an", "object"]}))

        with self.assertRaises(DomainError) as raised:
            gmail.folders()
        self.assertEqual(raised.exception.code, "external_result_invalid")


if __name__ == "__main__":
    unittest.main()
