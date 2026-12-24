"""``mail_engine.client.Engine``: the endpoint file is read on every call; every failure is a fixed ``DomainError``."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from qorqut_operations.contracts import DomainError

from qorqut.mail_engine import files
from qorqut.mail_engine.client import ENDPOINT_FILE, Engine, account_id_for, engine_directory

TOKEN = "t" * 40
SECRET = "SECRET-CLIENT-SECRET-VALUE"
REFRESH = "SECRET-REFRESH-KEY-VALUE"
FASTMAIL_TOKEN = "SECRET-FASTMAIL-API-TOKEN-VALUE"
ADDRESS = "me@example.com"


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.paths = SimpleNamespace(instance_root=Path(self.directory.name))
        self.seen = []
        self.answer = lambda request: httpx.Response(200, json={"ok": True})
        self.engine = Engine(self.paths, transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        self.seen.append(request)
        return self.answer(request)

    def write_endpoint(self, url="http://127.0.0.1:51234", token=TOKEN, **more):
        directory = files.private_directory(engine_directory(self.paths))
        files.write_private(directory, ENDPOINT_FILE, json.dumps({"url": url, "token": token, "pid": 1, "started_at": "now", **more}).encode())

    def refused(self, call, code=None, retryable=None):
        with self.assertRaises(DomainError) as caught:
            call()
        if code is not None:
            self.assertEqual(caught.exception.code, code)
        if retryable is not None:
            self.assertEqual(caught.exception.retryable, retryable)
        return caught.exception


class Endpoint(EngineCase):
    def test_no_endpoint_file_is_an_engine_that_is_down(self):
        self.refused(lambda: self.engine.request("GET", "/health/live"), "operation_unavailable", True)
        self.assertEqual(self.seen, [])

    def test_the_endpoint_file_is_read_on_every_call(self):
        self.write_endpoint(url="http://127.0.0.1:51234", token="a" * 40)
        self.engine.request("GET", "/accounts")
        self.write_endpoint(url="http://127.0.0.1:51999", token="b" * 40)         # the engine restarted
        self.engine.request("GET", "/accounts")
        self.assertEqual([(str(r.url), r.headers["authorization"]) for r in self.seen],
                         [("http://127.0.0.1:51234/accounts", "Bearer " + "a" * 40),
                          ("http://127.0.0.1:51999/accounts", "Bearer " + "b" * 40)])

    def test_the_file_going_away_is_the_engine_being_down_again(self):
        self.write_endpoint()
        self.engine.request("GET", "/accounts")
        (engine_directory(self.paths) / ENDPOINT_FILE).unlink()
        self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)

    def test_an_endpoint_that_is_not_a_loopback_http_address_is_refused_before_any_request(self):
        for url in ("http://example.com:80", "https://127.0.0.1:5000", "http://10.0.0.5:5000", "http://127.0.0.1",
                    "http://user:pw@127.0.0.1:5000", "http://127.0.0.1:5000/path", "file:///etc/passwd", "", None, 7):
            self.write_endpoint(url=url)
            self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)
        self.assertEqual(self.seen, [])

    def test_a_short_or_missing_token_is_refused(self):
        for token in ("short", "", None, "é" * 40):
            self.write_endpoint(token=token)
            self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)
        self.assertEqual(self.seen, [])

    def test_a_damaged_endpoint_file_is_the_engine_being_down(self):
        directory = files.private_directory(engine_directory(self.paths))
        for data in (b"{ not json", b"[]", b"\xff\xfe", b""):
            files.write_private(directory, ENDPOINT_FILE, data)
            self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)

    @unittest.skipUnless(os.name == "posix", "file modes")
    def test_an_endpoint_file_others_can_read_is_refused(self):
        self.write_endpoint()
        os.chmod(engine_directory(self.paths) / ENDPOINT_FILE, 0o644)
        self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)
        self.assertEqual(self.seen, [])

    @unittest.skipUnless(os.name == "posix", "symlinks")
    def test_an_endpoint_file_that_is_a_symlink_is_refused(self):
        self.write_endpoint()
        path = engine_directory(self.paths) / ENDPOINT_FILE
        target = path.with_name("elsewhere.json")
        path.rename(target)
        path.symlink_to(target)
        self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)


class Requests(EngineCase):
    def setUp(self):
        super().setUp()
        self.write_endpoint()

    def test_a_request_is_a_bearer_call_with_the_query_and_the_json_body(self):
        self.engine.request("PUT", "/accounts/g1", params={"a": 1}, json={"x": "y"})
        [request] = self.seen
        self.assertEqual((request.method, request.url.path, request.url.query), ("PUT", "/accounts/g1", b"a=1"))
        self.assertEqual(json.loads(request.content), {"x": "y"})
        self.assertEqual(request.headers["authorization"], "Bearer " + TOKEN)

    def test_the_parsed_json_object_is_returned(self):
        self.answer = lambda request: httpx.Response(200, json={"accounts": [1, 2]})
        self.assertEqual(self.engine.request("GET", "/accounts"), {"accounts": [1, 2]})

    def test_a_body_that_is_not_a_json_object_is_an_invalid_result(self):
        for content in (b"not json", b"[1]", b"\xff", b"null"):
            self.answer = lambda request, content=content: httpx.Response(200, content=content)
            self.refused(lambda: self.engine.request("GET", "/accounts"), "external_result_invalid")

    def test_binary_returns_the_bytes_and_the_headers(self):
        self.answer = lambda request: httpx.Response(200, content=b"\x00\x01PDF", headers={"content-type": "application/pdf"})
        result = self.engine.request("GET", "/gmail/attachments/x", binary=True)
        self.assertEqual((result["content"], result["headers"]["content-type"]), (b"\x00\x01PDF", "application/pdf"))

    def test_a_result_larger_than_the_bound_is_refused(self):
        from qorqut.mail_engine import client
        original, client.MAX_RESULT_BYTES = client.MAX_RESULT_BYTES, 1000
        self.addCleanup(setattr, client, "MAX_RESULT_BYTES", original)
        self.answer = lambda request: httpx.Response(200, content=b"x" * 5000)
        self.refused(lambda: self.engine.request("GET", "/accounts", ), "external_result_invalid")

    def test_a_path_that_could_leave_the_engine_is_refused_before_any_request(self):
        for path in ("accounts", "/a?x=1", "/a#b", "/a\\b", "http://evil/x", "//evil/x/../y", "/a/../b", "/a\0b", "", None):
            self.refused(lambda: self.engine.request("GET", path), "invalid_request")
        self.assertEqual(self.seen, [])

    def test_redirects_and_proxies_are_not_followed(self):
        self.answer = lambda request: httpx.Response(302, headers={"location": "http://127.0.0.1:1/else"})
        self.refused(lambda: self.engine.request("GET", "/accounts"))
        self.assertEqual(len(self.seen), 1)
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        self.addCleanup(os.environ.pop, "HTTP_PROXY", None)
        self.answer = lambda request: httpx.Response(200, json={})
        self.engine.request("GET", "/accounts")


class Failures(EngineCase):
    def setUp(self):
        super().setUp()
        self.write_endpoint()

    def test_an_engine_that_does_not_answer_is_retryable_operation_unavailable(self):
        for problem in (httpx.ConnectError("refused SECRET-ADDR"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("bad")):
            def fail(request, problem=problem):
                raise problem
            self.answer = fail
            error = self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)
            self.assertNotIn("SECRET", str(error) + error.message)

    def test_a_401_is_an_engine_that_restarted_and_is_retryable(self):
        self.answer = lambda request: httpx.Response(401, json={"error": "unauthorized"})
        self.refused(lambda: self.engine.request("GET", "/accounts"), "operation_unavailable", True)

    def test_a_404_is_not_found(self):
        self.answer = lambda request: httpx.Response(404, json={"error": "not_found"})
        self.refused(lambda: self.engine.request("GET", "/nothing"), "not_found", False)
        self.answer = lambda request: httpx.Response(404, content=b"plain")
        self.refused(lambda: self.engine.request("GET", "/nothing"), "not_found", False)

    def test_the_engines_own_error_name_passes_through_with_a_fixed_message(self):
        self.answer = lambda request: httpx.Response(400, json={"error": "invalid_request", "detail": ADDRESS + " " + SECRET})
        error = self.refused(lambda: self.engine.request("PUT", "/accounts/x", json={"a": 1}), "invalid_request", False)
        self.assertEqual(error.message, "The mail engine refused the request")
        self.assertNotIn(ADDRESS, repr(error.__dict__) + error.message)
        self.assertNotIn(SECRET, repr(error.__dict__) + error.message)

    def test_an_engine_name_that_is_not_a_plain_lowercase_name_is_mapped_by_status(self):
        for body, status, code, retryable in (({"error": "Bad Name; drop"}, 400, "validation_error", False),
                                              ({"error": "x" * 100}, 409, "validation_error", False),
                                              ({"error": None}, 429, "rate_limited", True),
                                              ({"error": ["list"]}, 502, "operation_unavailable", True),
                                              ({}, 500, "operation_unavailable", True)):
            self.answer = lambda request, body=body, status=status: httpx.Response(status, json=body)
            self.refused(lambda: self.engine.request("GET", "/accounts"), code, retryable)

    def test_a_retryable_engine_error_keeps_its_name_and_is_retryable(self):
        self.answer = lambda request: httpx.Response(503, json={"error": "provider_unavailable"})
        self.refused(lambda: self.engine.request("GET", "/accounts"), "provider_unavailable", True)

    def test_no_error_carries_the_token_or_the_body(self):
        self.answer = lambda request: httpx.Response(500, content=(TOKEN + SECRET).encode())
        error = self.refused(lambda: self.engine.request("GET", "/accounts"))
        self.assertNotIn(TOKEN, repr(error.__dict__) + error.message)
        self.assertNotIn(SECRET, repr(error.__dict__) + error.message)


class Calls(EngineCase):
    def setUp(self):
        super().setUp()
        self.write_endpoint()

    def test_account_id_is_g_and_sixteen_hex_of_the_lower_cased_address(self):
        self.assertEqual(account_id_for("Me@Example.com "), account_id_for("me@example.com"))
        self.assertRegex(account_id_for(ADDRESS), r"^g[0-9a-f]{16}$")
        self.assertNotEqual(account_id_for(ADDRESS), account_id_for("you@example.com"))

    def test_put_account_sends_the_four_fields_to_the_derived_id(self):
        self.answer = lambda request: httpx.Response(200, json={"account_id": "x", "state": "ready"})
        result = self.engine.put_account({"address": ADDRESS, "client_id": "cid", "client_secret": SECRET, "refresh_token": REFRESH, "ignored": 1})
        [request] = self.seen
        self.assertEqual((request.method, request.url.path), ("PUT", "/accounts/" + account_id_for(ADDRESS)))
        self.assertEqual(json.loads(request.content), {"kind": "gmail", "address": ADDRESS, "client_id": "cid",
                                                       "client_secret": SECRET, "refresh_token": REFRESH})
        self.assertEqual(result["state"], "ready")

    def test_put_account_uses_a_given_id_and_refuses_a_bad_one(self):
        record = {"address": ADDRESS, "client_id": "c", "client_secret": "s", "refresh_token": "r"}
        self.engine.put_account({**record, "account_id": "my-mailbox_1"})
        self.assertEqual(self.seen[0].url.path, "/accounts/my-mailbox_1")
        for bad in ("a/b", "..", "a b", "x" * 65, "é"):
            self.refused(lambda: self.engine.put_account({**record, "account_id": bad}), "validation_error")
        self.assertEqual(len(self.seen), 1)

    def test_put_account_refuses_a_record_without_all_four_fields_and_never_echoes_it(self):
        base = {"address": ADDRESS, "client_id": "c", "client_secret": SECRET, "refresh_token": REFRESH}
        for name in base:
            record = {key: value for key, value in base.items() if key != name}
            error = self.refused(lambda: self.engine.put_account(record), "validation_error")
            self.assertNotIn(SECRET, error.message + repr(error.__dict__))
        self.refused(lambda: self.engine.put_account({**base, "refresh_token": "  "}), "validation_error")
        self.refused(lambda: self.engine.put_account({**base, "kind": "fastmail"}), "validation_error")
        self.refused(lambda: self.engine.put_account("not a dict"), "validation_error")
        self.assertEqual(self.seen, [])

    def test_put_account_sends_a_fastmail_record_to_the_given_id(self):
        self.answer = lambda request: httpx.Response(200, json={"account_id": "fm-1", "kind": "fastmail", "state": "ready"})
        result = self.engine.put_account({"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN,
                                          "address": ADDRESS, "client_secret": SECRET, "ignored": 1})
        [request] = self.seen
        self.assertEqual((request.method, request.url.path), ("PUT", "/accounts/fm-1"))
        self.assertEqual(json.loads(request.content), {"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN})
        self.assertEqual(result["kind"], "fastmail")

    def test_a_fastmail_record_may_name_the_jmap_account(self):
        self.engine.put_account({"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN, "jmap_account_id": "u123"})
        self.assertEqual(json.loads(self.seen[0].content),
                         {"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN, "jmap_account_id": "u123"})
        self.engine.put_account({"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN, "jmap_account_id": None})
        self.assertNotIn("jmap_account_id", json.loads(self.seen[1].content))

    def test_a_fastmail_record_needs_its_own_id_and_token_and_never_gets_an_id_from_an_address(self):
        base = {"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN}
        for name in ("account_id", "api_token"):
            record = {key: value for key, value in base.items() if key != name}
            error = self.refused(lambda: self.engine.put_account({**record, "address": ADDRESS}), "validation_error")
            self.assertNotIn(FASTMAIL_TOKEN, error.message + repr(error.__dict__))
        for bad in ({"api_token": "  "}, {"api_token": 7}, {"account_id": "a/b"}, {"account_id": "x" * 65},
                    {"account_id": ""}, {"account_id": 5}, {"jmap_account_id": 5}, {"jmap_account_id": ""}):
            error = self.refused(lambda: self.engine.put_account({**base, **bad}), "validation_error")
            self.assertNotIn(FASTMAIL_TOKEN, error.message + repr(error.__dict__))
        self.assertEqual(self.seen, [])

    def test_a_fastmail_token_is_never_in_an_error_the_engine_made(self):
        self.answer = lambda request: httpx.Response(400, json={"error": "invalid_account", "echo": json.loads(request.content)})
        error = self.refused(lambda: self.engine.put_account(
            {"kind": "fastmail", "account_id": "fm-1", "api_token": FASTMAIL_TOKEN}), "invalid_account")
        self.assertNotIn(FASTMAIL_TOKEN, repr(error.__dict__) + error.message)

    def test_a_credential_is_never_in_an_error_the_engine_made(self):
        self.answer = lambda request: httpx.Response(400, json={"error": "invalid_request", "echo": json.loads(request.content)})
        error = self.refused(lambda: self.engine.put_account(
            {"address": ADDRESS, "client_id": "c", "client_secret": SECRET, "refresh_token": REFRESH}))
        self.assertNotIn(SECRET, repr(error.__dict__) + error.message)
        self.assertNotIn(REFRESH, repr(error.__dict__) + error.message)

    def test_delete_account_says_whether_it_was_there(self):
        self.answer = lambda request: httpx.Response(200, json={"removed": True})
        self.assertTrue(self.engine.delete_account("g1"))
        self.answer = lambda request: httpx.Response(200, json={"removed": False})
        self.assertFalse(self.engine.delete_account("g1"))
        self.assertEqual([(r.method, r.url.path) for r in self.seen], [("DELETE", "/accounts/g1")] * 2)
        self.refused(lambda: self.engine.delete_account("a/b"), "validation_error")

    def test_arrivals_asks_for_the_page_and_checks_the_answer(self):
        self.answer = lambda request: httpx.Response(200, json={"items": [{"seq": 5}], "latest": 5})
        self.assertEqual(self.engine.arrivals(4, 50), {"items": [{"seq": 5}], "latest": 5})
        self.assertEqual((self.seen[0].url.path, self.seen[0].url.query), ("/arrivals", b"after=4&limit=50"))
        for bad in ({"items": "x", "latest": 1}, {"items": [], "latest": "1"}, {"items": []}, {"latest": 1}):
            self.answer = lambda request, bad=bad: httpx.Response(200, json=bad)
            self.refused(lambda: self.engine.arrivals(0, 10), "external_result_invalid")

    def test_arrivals_refuses_a_page_the_engine_would_refuse(self):
        for after, limit in ((-1, 10), (0, 0), (0, 201), ("0", 10), (0, "10"), (True, 10), (0, 1.5)):
            self.refused(lambda: self.engine.arrivals(after, limit), "validation_error")
        self.assertEqual(self.seen, [])

    def test_accounts_returns_the_list(self):
        self.answer = lambda request: httpx.Response(200, json={"accounts": [{"account_id": "g1", "state": "ready"}]})
        self.assertEqual(self.engine.accounts(), [{"account_id": "g1", "state": "ready"}])
        self.answer = lambda request: httpx.Response(200, json={"accounts": "x"})
        self.refused(lambda: self.engine.accounts(), "external_result_invalid")


if __name__ == "__main__":
    unittest.main()
