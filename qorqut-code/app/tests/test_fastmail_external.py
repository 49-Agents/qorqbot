"""Paper's sender routes on an email engine that runs on its own: the optional private file that names it, the route client Paper
calls, and the carry-over that writes the file from an old selection entry. The engine is an ``httpx.MockTransport``; nothing here
contacts a network, and every token is a fake."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

import httpx

from qorqut.extension_private import PrivateFolder
from qorqut_operations.contracts import DomainError

from test_fastmail_support import CODE  # noqa: F401 - puts the Fastmail folder's code first on the path

from qorqut.bootstrap import fastmail_carry_over as carry
from qorqut_fastmail import external
from qorqut_fastmail.extension import Fastmail

TOKEN = "fake-engine-admin-token-0001-abcdefghijklmnop"
URL = "http://127.0.0.1:8787"
VIEW = {"route_id": "r1", "revision": 1, "generation": 2, "client_id": "paper", "project_id": "p1", "mailbox_ref": "m", "purpose": "outreach",
        "sender_ref": "s", "active": True, "state": "ready", "ready": True, "blocker": None}
BODY = {"request_id": "qr-p1-2-1", "client_id": "paper", "project_id": "p1", "sender_ref": "s", "generation": 2, "active": True}


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.instance = self.root / "instance"
        self.instance.mkdir(mode=0o700)
        self.folder = PrivateFolder(self.instance, "fastmail")
        self.token_file = self.root / "engine-admin-token"
        self.token_file.write_text(TOKEN + "\n")
        self.token_file.chmod(0o600)
        self.record = {"engine_url": URL, "admin_token_file": str(self.token_file)}

    def write(self, record=None):
        self.folder.write(external.FILE, json.dumps(self.record if record is None else record).encode())


class ConfigTest(Base):
    def test_a_record_with_exactly_the_two_keys_names_the_engine(self):
        engine = external.parse(self.record)
        self.assertEqual((engine.engine_url, engine.admin_token_file), (URL, self.token_file))
        self.assertEqual(external.parse({**self.record, "engine_url": URL + "/"}).engine_url, URL)
        self.assertEqual(external.parse({**self.record, "engine_url": "http://100.64.1.2:8835"}).engine_url, "http://100.64.1.2:8835")

    def test_anything_else_is_refused(self):
        for record in ({**self.record, "account_id": "u1"}, {"engine_url": URL}, {"admin_token_file": str(self.token_file)}, "x", None, [],
                       {**self.record, "engine_url": "http://localhost:8787"}, {**self.record, "engine_url": "http://example.org"},
                       {**self.record, "engine_url": "http://8.8.8.8:1"}, {**self.record, "engine_url": "http://127.0.0.1:1/path"},
                       {**self.record, "engine_url": "ftp://127.0.0.1"}, {**self.record, "engine_url": "http://u:p@127.0.0.1:1"},
                       {**self.record, "engine_url": "http://127.0.0.1:1/?q=1"}, {**self.record, "engine_url": 5},
                       {**self.record, "admin_token_file": "relative/token"}, {**self.record, "admin_token_file": "/a/../b"},
                       {**self.record, "admin_token_file": "/a\0b"}, {**self.record, "admin_token_file": 5}):
            with self.assertRaises(DomainError, msg=repr(record)) as caught:
                external.parse(record)
            self.assertEqual(caught.exception.code, "invalid_installation")

    def test_no_file_or_a_file_that_is_not_a_valid_record_is_no_engine(self):
        self.assertIsNone(external.load(self.folder))
        for data in (b"not json", b"[]", json.dumps({**self.record, "x": 1}).encode(), json.dumps({"engine_url": "http://example.org",
                                                                                                    "admin_token_file": "/x"}).encode()):
            self.folder.write(external.FILE, data)
            self.assertIsNone(external.load(self.folder))
        self.write()
        self.assertEqual(external.load(self.folder).engine_url, URL)

    def test_a_file_that_is_not_private_is_no_engine_and_is_never_read(self):
        self.write()
        os.chmod(self.folder.path / external.FILE, 0o644)
        self.assertIsNone(external.load(self.folder))

    def test_the_token_is_read_from_its_private_file_and_a_loose_short_or_missing_one_is_refused(self):
        engine = external.parse(self.record)
        self.assertEqual(engine.admin_token(), TOKEN)
        for prepare in (lambda: self.token_file.chmod(0o644), lambda: (self.token_file.chmod(0o600), self.token_file.write_text("short")),
                        lambda: (self.token_file.unlink())):
            prepare()
            with self.assertRaises(DomainError) as caught:
                engine.admin_token()
            self.assertEqual(caught.exception.code, "operation_unavailable")
            self.assertNotIn(str(self.token_file), caught.exception.message)

    def test_a_link_to_the_token_file_is_refused(self):
        link = self.root / "link"
        link.symlink_to(self.token_file)
        with self.assertRaises(DomainError):
            external.parse({**self.record, "admin_token_file": str(link)}).admin_token()


class RouteClientTest(Base):
    def setUp(self):
        super().setUp()
        self.seen, self.answer = [], lambda request: httpx.Response(200, json=VIEW)
        transport = httpx.MockTransport(self.handle)
        self.client = external.RouteClient(external.parse(self.record), client_factory=lambda **options: httpx.Client(transport=transport, **options))

    def handle(self, request):
        self.seen.append(request)
        return self.answer(request)

    def test_papers_two_calls_post_to_the_engines_integration_routes_with_the_administration_token(self):
        self.assertEqual(self.client.route_change("ensure", BODY), VIEW)
        self.assertEqual(self.client.route_change("deactivate", {"request_id": "r", "client_id": "paper", "project_id": "p1", "generation": 2}), VIEW)
        first, second = self.seen
        self.assertEqual((first.method, first.url.host, first.url.port, first.url.path), ("POST", "127.0.0.1", 8787, "/integrations/routes/ensure"))
        self.assertEqual(second.url.path, "/integrations/routes/deactivate")
        self.assertEqual(json.loads(first.content), BODY)
        self.assertEqual(first.headers["authorization"], "Bearer " + TOKEN)

    def test_the_listing_reads_the_clients_routes(self):
        self.answer = lambda request: httpx.Response(200, json={"routes": [VIEW]})
        self.assertEqual(self.client.routes("paper"), [VIEW])
        [request] = self.seen
        self.assertEqual((request.method, request.url.path, request.url.query), ("GET", "/integrations/routes", b"client_id=paper"))

    def test_the_refusals_keep_the_codes_papers_worker_reads(self):
        def refused(status, body=None, call=lambda: self.client.route_change("ensure", BODY)):
            self.answer = lambda request: httpx.Response(status, json=body if body is not None else {})
            with self.assertRaises(DomainError) as caught:
                call()
            return caught.exception
        self.assertEqual(refused(401).code, "external_auth_failed")
        self.assertEqual(refused(403).code, "external_auth_failed")
        self.assertEqual(refused(409, {"error": "route_generation_stale"}).code, "route_generation_stale")
        self.assertEqual(refused(400, {"error": "not a plain word!"}).code, "route_rejected")
        self.assertEqual(refused(404).code, "route_rejected")
        problem = refused(500)
        self.assertEqual((problem.code, problem.retryable), ("email_unavailable", True))
        self.assertEqual(refused(200, {"route_id": "x"}).code, "email_unavailable")
        self.assertEqual(refused(200, {"routes": [{"x": 1}]}, lambda: self.client.routes("paper")).code, "external_result_invalid")

    def test_an_engine_that_does_not_answer_is_retryable_and_an_unknown_action_is_not_sent(self):
        def down(request):
            raise httpx.ConnectError("refused 127.0.0.1:8787")
        self.answer = down
        with self.assertRaises(DomainError) as caught:
            self.client.route_change("ensure", BODY)
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("email_unavailable", True))
        self.assertNotIn(TOKEN, caught.exception.message)
        self.seen.clear()
        with self.assertRaises(DomainError) as caught:
            self.client.route_change("delete", BODY)
        self.assertEqual(caught.exception.code, "operation_unavailable")
        self.assertEqual(len(self.seen), 0)


class ExtensionTest(Base):
    def made(self, **options):
        extension = Fastmail(**options)
        extension.runtime = NS(extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        return extension

    def test_papers_lookup_finds_a_callable_that_answers_none_without_the_file_and_before_install(self):
        extension = Fastmail()
        self.assertTrue(callable(getattr(extension, "route_client", None)))
        self.assertIsNone(extension.route_client())
        self.assertIsNone(self.made().route_client())

    def test_with_the_file_it_answers_the_route_client_and_reads_nothing_else(self):
        self.write()
        client = self.made().route_client()
        self.assertIsInstance(client, external.RouteClient)
        self.assertEqual(client.config.engine_url, URL)
        self.assertIsNone(client._token, "the token is read only when a request needs it")
        self.assertEqual(sorted(path.name for path in self.folder.path.iterdir()), [external.FILE])

    def test_the_file_is_read_when_it_is_asked_for_so_a_new_file_is_found_without_a_restart(self):
        extension = self.made()
        self.assertIsNone(extension.route_client())
        self.write()
        self.assertIsNotNone(extension.route_client())
        os.chmod(self.folder.path / external.FILE, 0o644)
        self.assertIsNone(extension.route_client())

    def test_the_mail_tools_never_use_this_engine(self):
        self.write()
        extension = self.made()
        self.assertIsNot(extension.client().__class__, external.RouteClient)
        self.assertFalse(hasattr(extension.client(), "route_change"))

    def test_the_carry_over_writes_the_file_from_an_old_entry_and_papers_call_then_works(self):
        (self.instance / "config").mkdir(mode=0o700)
        config = self.instance / "config/extensions.json"
        config.write_text(json.dumps({"extensions": [{"factory": carry.FASTMAIL_FACTORY, "config": self.record}]}))
        config.chmod(0o600)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertTrue(carry.carry_over(self.instance))
        self.assertEqual(errors.getvalue(), "")
        seen = []
        transport = httpx.MockTransport(lambda request: (seen.append(request), httpx.Response(200, json=VIEW))[1])
        client = self.made(client_factory=lambda **options: httpx.Client(transport=transport, **options)).route_client()
        self.assertEqual(client.route_change("ensure", BODY), VIEW)
        self.assertEqual(seen[0].headers["authorization"], "Bearer " + TOKEN)
        self.assertEqual(json.loads(config.read_text()), {"extensions": []})


if __name__ == "__main__":
    unittest.main()
