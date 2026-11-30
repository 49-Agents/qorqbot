"""The mail-engine seams of the extension contract, and the Fastmail extension's arrival source."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "extensions" / "qorqut-fastmail"))

import httpx  # noqa: E402
from qorqut_fastmail.arrivals import NAME, RETRY_UNSUPPORTED_SECONDS, ArrivalSource  # noqa: E402
from qorqut_fastmail.client import EngineClient  # noqa: E402
from qorqut_fastmail.config import from_config  # noqa: E402
from qorqut_fastmail.extension import Fastmail  # noqa: E402
from qorqut_operations.contracts import DomainError  # noqa: E402

from qorqut.extensions import BUILT_IN_MAIL_SOURCE, NO_EXTENSIONS, Extension, ExtensionSet, SourceHandler, SourceHandlers  # noqa: E402

ACCOUNT = {"kind": "gmail", "address": "me@example.com", "client_id": "c", "client_secret": "s", "refresh_token": "r"}


class Source:
    def __init__(self, name):
        self.name = name

    def arrivals(self, after, limit):
        return {"items": [], "latest": 0}


def extension(identifier, *, sources=(), accounts=(), fail=False):
    class Made(Extension):
        id = identifier

        def mail_arrival_sources(self):
            return tuple(sources)

        def mail_accounts(self):
            if fail:
                raise RuntimeError("could not read the connection: secret-detail")
            return tuple(accounts)
    return Made()


class Seams(unittest.TestCase):
    def test_an_extension_that_says_nothing_has_no_accounts_and_no_sources(self):
        plain = type("Plain", (Extension,), {"id": "plain"})()
        self.assertEqual((plain.mail_accounts(), plain.mail_arrival_sources()), ((), ()))
        self.assertEqual((NO_EXTENSIONS.mail_accounts(), NO_EXTENSIONS.mail_arrival_sources), ((), ()))
        self.assertEqual(ExtensionSet((plain,)).mail_arrival_sources, ())

    def test_the_sources_of_every_extension_are_collected_in_extension_order(self):
        one, two, three = Source("alpha"), Source("beta"), Source("gamma")
        selection = ExtensionSet((extension("zed", sources=[three]), extension("abc", sources=[one, two])))
        self.assertEqual(selection.mail_arrival_sources, (one, two, three))

    def test_a_source_that_would_clash_or_is_malformed_is_refused_at_selection(self):
        for bad in (Source(BUILT_IN_MAIL_SOURCE), Source("Upper"), Source("with space"), Source(""), Source(None), object(),
                    SimpleNamespace(name="no_arrivals")):
            with self.assertRaises(DomainError, msg=repr(bad)) as caught:
                ExtensionSet((extension("one", sources=[bad]),))
            self.assertEqual(caught.exception.code, "invalid_installation")
        with self.assertRaises(DomainError):
            ExtensionSet((extension("one", sources=[Source("same")]), extension("two", sources=[Source("same")])))
        with self.assertRaises(DomainError):
            ExtensionSet((extension("one", sources=[Source("same"), Source("same")]),))

    def test_accounts_are_collected_from_every_extension_as_copies(self):
        listed = {**ACCOUNT, "address": "a@example.com"}
        selection = ExtensionSet((extension("one", accounts=[listed]), extension("two", accounts=[{**ACCOUNT, "address": "b@example.com"}])))
        accounts = selection.mail_accounts()
        self.assertEqual([a["address"] for a in accounts], ["a@example.com", "b@example.com"])
        accounts[0]["address"] = "changed"
        self.assertEqual(listed["address"], "a@example.com")

    def test_an_extension_whose_account_read_fails_is_named_in_the_log_and_the_others_still_count(self):
        selection = ExtensionSet((extension("broken", fail=True), extension("fine", accounts=[ACCOUNT]), extension("junk", accounts=["x", 3])))
        with self.assertLogs("qorqut.extensions", level="WARNING") as logged:
            accounts = selection.mail_accounts()
        self.assertEqual([a["address"] for a in accounts], ["me@example.com"])
        self.assertEqual(len(logged.output), 1)
        self.assertIn("broken", logged.output[0])
        self.assertNotIn("secret-detail", logged.output[0])

    def test_joined_source_handlers_serve_both_and_leave_the_original_alone(self):
        mine, host = SourceHandler("mine"), SourceHandler("host_owned")
        original = SourceHandlers([mine])
        joined = original.joined(host)
        self.assertIs(joined.get("mine"), mine)
        self.assertIs(joined.get("host_owned"), host)
        self.assertIsNone(original.get("host_owned"))
        self.assertTrue(SourceHandlers(()).joined(host))
        self.assertIs(NO_EXTENSIONS.sources.joined(host).get("host_owned"), host)

    def test_joining_a_type_that_is_already_handled_is_refused(self):
        with self.assertRaises(Exception):
            SourceHandlers([SourceHandler("same")]).joined(SourceHandler("same"))


class FastmailArrivals(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.seen, self.now = [], [1000.0]
        self.answer = lambda request: httpx.Response(200, json={"items": [], "latest": 0})
        config = from_config({"engine_url": "http://127.0.0.1:8787", "admin_token_file": str(Path(self.directory.name) / "token")})
        transport = httpx.MockTransport(self.handle)
        self.client = EngineClient(config, client_factory=lambda **options: httpx.Client(transport=transport, **options), token="t" * 40)
        self.source = ArrivalSource(lambda: self.client, clock=lambda: self.now[0])

    def handle(self, request):
        self.seen.append(request)
        return self.answer(request)

    def refused(self, code, retryable=None):
        with self.assertRaises(DomainError) as caught:
            self.source.arrivals(0, 10)
        self.assertEqual(caught.exception.code, code)
        if retryable is not None:
            self.assertEqual(caught.exception.retryable, retryable)
        self.assertNotIn("t" * 40, caught.exception.message)

    def test_the_extension_declares_one_named_source_without_contacting_anything(self):
        config = from_config({"engine_url": "http://127.0.0.1:8787", "admin_token_file": str(Path(self.directory.name) / "token")})
        made = Fastmail(config, client_factory=lambda **options: self.fail("nothing is contacted when a source is declared"))
        sources = made.mail_arrival_sources()
        self.assertEqual([source.name for source in sources], [NAME])
        self.assertIs(made.mail_arrival_sources()[0], sources[0])
        self.assertEqual(made.mail_accounts(), ())
        self.assertEqual([source.name for source in ExtensionSet((made,)).mail_arrival_sources], ["fastmail_engine"])

    def test_a_page_is_asked_of_the_configured_engine_with_its_token_and_passed_on(self):
        page = {"items": [{"seq": 7, "account_id": "a", "address": "me@example.com", "sender": "S", "subject": "T"}], "latest": 7}
        self.answer = lambda request: httpx.Response(200, json=page)
        self.assertEqual(self.source.arrivals(6, 50), page)
        [request] = self.seen
        self.assertEqual((request.method, request.url.host, request.url.port, request.url.path, request.url.query),
                         ("GET", "127.0.0.1", 8787, "/arrivals", b"after=6&limit=50"))
        self.assertEqual(request.headers["authorization"], "Bearer " + "t" * 40)

    def test_an_engine_without_arrivals_is_not_supported_quietly_and_asked_again_once_an_hour(self):
        self.answer = lambda request: httpx.Response(404, json={"error": "not_found"})
        self.assertEqual(self.source.arrivals(0, 1), {"items": [], "latest": None})
        self.assertEqual(len(self.seen), 1)
        self.now[0] += RETRY_UNSUPPORTED_SECONDS - 1
        for _ in range(5):
            self.assertEqual(self.source.arrivals(0, 1), {"items": [], "latest": None})
        self.assertEqual(len(self.seen), 1)                      # not asked inside the hour
        self.now[0] += 2
        self.assertEqual(self.source.arrivals(0, 1)["latest"], None)
        self.assertEqual(len(self.seen), 2)                      # asked again, still not supported, quiet again
        self.answer = lambda request: httpx.Response(200, json={"items": [], "latest": 4})
        self.now[0] += RETRY_UNSUPPORTED_SECONDS + 1
        self.assertEqual(self.source.arrivals(0, 1), {"items": [], "latest": 4})      # an upgraded engine is noticed
        self.now[0] += 1
        self.source.arrivals(0, 1)
        self.assertEqual(len(self.seen), 4)                      # and asked every time again

    def test_auth_refusals_unavailable_and_bad_answers_are_fixed_codes(self):
        for status, code, retryable in ((401, "external_auth_failed", False), (403, "external_auth_failed", False),
                                        (500, "operation_unavailable", True), (400, "operation_unavailable", True)):
            self.answer = lambda request, status=status: httpx.Response(status, json={"error": "x", "detail": "secret-detail"})
            self.refused(code, retryable)
        for content in (b"not json", b"[]", b'{"items": "x", "latest": 1}', b'{"items": [], "latest": "1"}', b'{"items": []}'):
            self.answer = lambda request, content=content: httpx.Response(200, content=content)
            self.refused("external_result_invalid")

    def test_an_engine_that_does_not_answer_is_retryable_and_remembers_nothing(self):
        def down(request):
            raise httpx.ConnectError("refused 127.0.0.1:8787")
        self.answer = down
        self.refused("operation_unavailable", True)
        self.answer = lambda request: httpx.Response(200, json={"items": [], "latest": 2})
        self.assertEqual(self.source.arrivals(0, 1)["latest"], 2)

    def test_a_page_larger_than_the_bound_is_refused(self):
        import qorqut_fastmail.arrivals as module
        original, module.MAX_PAGE_BYTES = module.MAX_PAGE_BYTES, 500
        self.addCleanup(setattr, module, "MAX_PAGE_BYTES", original)
        self.answer = lambda request: httpx.Response(200, content=b"x" * 2000)
        self.refused("external_result_invalid")


if __name__ == "__main__":
    unittest.main()
