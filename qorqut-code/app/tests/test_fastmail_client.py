"""The Fastmail tools' client: the email engine's account routes for the one connected account, called through the host's engine
client. The engine is a fake that records every call; nothing here contacts Fastmail or any network."""
import json
import unittest

from qorqut_operations.contracts import DomainError

from test_fastmail_support import ACCOUNT, ADDRESS, CAPABILITIES, JMAP, FakeEngine, FakeHost, digest_of, message, path, routes

from qorqut_fastmail.client import ENGINE_ERRORS, NOT_CONNECTED, NOT_FOUND, FastmailClient, action_digest, translate


class Base(unittest.TestCase):
    def setUp(self):
        self.engine = FakeEngine(routes())
        self.host = FakeHost(self.engine)
        self.client = FastmailClient(self.host)

    def fail(self, route, error, method="GET"):
        self.engine.routes[(method, path(route))] = error


class RouteTests(Base):
    def test_every_read_goes_to_the_registry_id_of_the_connected_account(self):
        self.client.capabilities()
        self.client.folders()
        self.client.identities()
        self.client.search({"q": "x", "limit": 5})
        self.client.message("m1")
        self.client.thread("t1", position=0, limit=10)
        self.assertEqual([(method, route) for method, route, _, _ in self.engine.calls],
                         [("GET", path(suffix)) for suffix in ("metadata", "folders", "identities", "messages", "messages/m1", "threads/t1")])
        self.assertTrue(all(route.startswith("/accounts/" + ACCOUNT + "/") for _, route, _, _ in self.engine.calls))
        self.assertEqual(self.engine.calls[3][2], {"q": "x", "limit": 5})
        self.assertEqual(self.engine.calls[5][2], {"position": 0, "limit": 10})

    def test_an_identity_is_escaped_into_one_path_segment(self):
        self.engine.routes[("GET", path("messages/a%2Fb%3Fc"))] = {"message": message("a/b?c")}
        self.assertEqual(self.client.message("a/b?c")["message"]["id"], "a/b?c")

    def test_a_mutation_posts_the_typed_fields_with_its_request_id_and_action_once(self):
        receipt = {"request_id": "r1", "state": "completed"}
        self.engine.routes[("POST", path("actions"))] = receipt
        self.assertEqual(self.client.mutation("r1", "send", {"account_id": ACCOUNT, "to": ["a@example.org"]}), receipt)
        [(method, route, params, body)] = self.engine.calls
        self.assertEqual((method, route, params), ("POST", path("actions"), None))
        self.assertEqual(body, {"account_id": ACCOUNT, "to": ["a@example.org"], "request_id": "r1", "action": "send"})

    def test_the_digest_is_the_one_the_engine_computes_over_the_body_it_received(self):
        body = {"account_id": ACCOUNT, "to": ["a@example.org"], "request_id": "r1", "action": "send"}
        self.assertEqual(action_digest("r1", "send", {"account_id": ACCOUNT, "to": ["a@example.org"]}), digest_of(body))
        self.assertEqual(FastmailClient.action_digest("r1", "send", {}), digest_of({"request_id": "r1", "action": "send"}))

    def test_an_attachment_range_comes_back_as_bytes_and_headers(self):
        self.engine.binary = {"content": b"abc", "headers": {"x-attachment-total": "3", "x-attachment-offset": "0"}}
        chunk = self.client.attachment("blob/1", "m1", offset=0, limit=10)
        self.assertEqual(chunk["content"], b"abc")
        [(method, route, params, _)] = self.engine.calls
        self.assertEqual((method, route, params), ("GET", path("attachments/blob%2F1"), {"message_id": "m1", "offset": 0, "limit": 10}))
        self.engine.binary = {"content": "text", "headers": {}}
        with self.assertRaises(DomainError) as caught:
            self.client.attachment("b", "m1")
        self.assertEqual(caught.exception.code, "external_result_invalid")

    def test_a_receipt_that_is_not_there_is_none_and_a_message_that_is_gone_is_not_found(self):
        self.fail("actions/r1", DomainError("operation_not_found", "x"))
        self.assertIsNone(self.client.receipt("r1"))
        self.fail("messages/m1", DomainError("account_message_not_found", "x"))
        with self.assertRaises(DomainError) as caught:
            self.client.message("m1")
        self.assertEqual((caught.exception.code, caught.exception.message), ("not_found", "The provider message no longer exists"))


class ConnectionTests(Base):
    def test_nothing_is_asked_of_the_engine_while_fastmail_is_not_connected(self):
        client = FastmailClient(FakeHost(self.engine, connection=None))
        for call in (client.capabilities, client.folders, client.identities, lambda: client.search({}), lambda: client.message("m1"),
                     lambda: client.receipt("r1"), lambda: client.mutation("r", "send", {}), client.account_id):
            with self.assertRaises(DomainError) as caught:
                call()
            self.assertEqual((caught.exception.code, caught.exception.message), ("operation_unavailable", NOT_CONNECTED))
        self.assertEqual(self.engine.calls, [])

    def test_a_record_without_the_engine_account_id_counts_as_not_connected(self):
        for record in ({"address": ADDRESS}, {"account_id": "", "jmap_account_id": JMAP}, {"account_id": ACCOUNT}, "x"):
            self.assertIsNone(FastmailClient(FakeHost(self.engine, connection=record)).connection() if isinstance(record, dict) else None)

    def test_the_connection_is_asked_for_every_call_so_a_new_account_is_never_held(self):
        self.client.capabilities()
        self.host.connection_ = {**self.host.connection_, "account_id": "fother", "jmap_account_id": "uother"}
        self.engine.routes[("GET", "/accounts/fother/metadata")] = {"account_id": "fother"}
        self.assertEqual(self.client.capabilities(), {"account_id": "fother"})

    def test_a_name_from_before_the_conversion_means_the_connected_account(self):
        self.assertEqual(self.client.engine_account(JMAP), ACCOUNT)
        self.assertEqual(self.client.engine_account(ACCOUNT), ACCOUNT)
        self.assertEqual(self.client.engine_account("someone-else"), "someone-else")
        self.assertEqual(FastmailClient(FakeHost(self.engine, connection=None)).engine_account(JMAP), JMAP)


class RefusalTests(Base):
    def refused(self, code, retryable=False, call=lambda client: client.capabilities()):
        self.fail("metadata", DomainError(code, "The mail engine refused the request", retryable=retryable))
        with self.assertRaises(DomainError) as caught:
            call(self.client)
        return caught.exception

    def test_the_engines_own_names_become_this_extensions_fixed_codes(self):
        expected = {"account_sender_identity_denied": "fastmail_sender_identity_denied", "account_identity_mismatch": "fastmail_account_mismatch",
                    "account_request_conflict": "fastmail_request_conflict", "account_draft_request_collision": "fastmail_request_conflict",
                    "invalid_account_action": "validation_error", "invalid_account_request": "validation_error",
                    "request_too_large": "validation_error"}
        for engine, code in expected.items():
            self.assertEqual(self.refused(engine).code, code, engine)
        for code, _, _ in ENGINE_ERRORS.values():
            self.assertTrue(code.startswith("fastmail_") or code in {"validation_error", "operation_unavailable"}, code)

    def test_an_engine_that_does_not_hold_the_account_yet_is_unavailable_and_worth_retrying(self):
        problem = self.refused("account_not_found")
        self.assertEqual((problem.code, problem.retryable), ("operation_unavailable", True))

    def test_every_not_found_is_one_fixed_not_found(self):
        for code in NOT_FOUND:
            problem = self.refused(code)
            self.assertEqual((problem.code, problem.message), ("not_found", "The Fastmail item does not exist"), code)

    def test_anything_the_engine_marks_retryable_is_the_one_pending_code_the_program_waits_on(self):
        for code in ("fastmail_request_failed", "rate_limited", "operation_unavailable", "provider_unavailable"):
            problem = self.refused(code, retryable=True)
            self.assertEqual((problem.code, problem.retryable), ("operation_unavailable", True), code)

    def test_any_other_refusal_is_a_plain_rejected_request_that_names_no_engine_text(self):
        for code in ("account_folder_write_denied", "account_protected_folder", "something_new"):
            problem = self.refused(code)
            self.assertEqual((problem.code, problem.message, problem.retryable), ("validation_error", "The mail engine rejected the request", False))

    def test_a_result_that_is_not_an_object_is_refused_and_the_engines_own_invalid_result_passes(self):
        self.fail("metadata", ["not", "an", "object"])
        with self.assertRaises(DomainError) as caught:
            self.client.capabilities()
        self.assertEqual(caught.exception.code, "external_result_invalid")
        self.assertEqual(translate(DomainError("external_result_invalid", "x")).code, "external_result_invalid")

    def test_a_refusal_never_carries_a_request_value(self):
        self.engine.routes[("POST", path("actions"))] = DomainError("account_sender_identity_denied", "The mail engine refused the request")
        with self.assertRaises(DomainError) as caught:
            self.client.mutation("r1", "send", {"to": ["secret@example.org"], "body": "SECRET BODY"})
        self.assertNotIn("secret", json.dumps([caught.exception.code, caught.exception.message]).lower())


if __name__ == "__main__":
    unittest.main()
