"""The mail-engine seams of the extension contract. Fastmail has no arrival source of its own: the built-in engine's own list
carries its mail, as it carries Gmail's."""
import unittest
from types import SimpleNamespace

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


if __name__ == "__main__":
    unittest.main()
