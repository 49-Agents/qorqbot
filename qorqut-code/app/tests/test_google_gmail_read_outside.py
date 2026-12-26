"""A Gmail read's engine call runs with the database unit closed, and answers what the read handler answers.

The engine keeps its read unit open while a read handler runs, so a Gmail read used to hold a pooled connection for its
engine calls. These tests wrap the real ``Database`` and count the units open at any moment; the fake engine records how
many were open when it was asked. Nothing here contacts Google, the email engine or any network.
"""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from qorqut_operations.application import Application
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, new_id, plain

from read_outside_support import AllowPolicy, CountedDatabase
from test_google_gmail_support import CAPABILITIES, FakeEngine, FakeHost, IDENTITY, message, path, runtime

from qorqut_google.gmail.client import NOT_CONNECTED
from qorqut_google.gmail.operations import CAPABILITY, READS, GmailOperations


def routes():
    """The fake engine's canned answers: the same ones the Gmail operations tests use."""
    return {("GET", path("metadata")): CAPABILITIES,
            ("GET", path("folders")): {"state": "f1", "folders": CAPABILITIES["folders"]},
            ("GET", path("identities")): {"identities": [IDENTITY]},
            ("GET", path("messages")): {"ids": ["m1"], "position": 0, "total": 1},
            ("GET", path("messages/m1")): {"message": message("m1"), "expected_state": "s1"},
            ("GET", path("threads/t1")): {"id": "t1", "emailIds": ["m1"], "position": 0, "total": 1, "has_more": False}}

# Every Gmail read, with the arguments that make it ask the engine. ``receipt_get`` is here because it calls the engine
# too: it reads the job row of a change and then the engine's receipt.
OUTSIDE = {"google_gmail_capabilities_get": {}, "google_gmail_identities_list": {}, "google_gmail_folders_list": {},
           "google_gmail_messages_search": {"q": "x"}, "google_gmail_message_get": {"message_id": "m1"},
           "google_gmail_thread_get": {"thread_id": "t1"},
           "google_gmail_attachment_get": {"attachment_id": "a1", "message_id": "m1"},
           "google_gmail_receipt_get": {"request_id": "r1"}}
# One engine request per read: the account identity comes from the connection record, not from the engine.
ENGINE_CALLS = 8


class CountingEngine(FakeEngine):
    """The fake engine, recording how many database units were open at each request.

    The counter is attached after the runtime is built: the store it wraps is what ``runtime`` creates."""

    counting = None

    def __init__(self, routes=None):
        super().__init__(routes)
        self.open_units = []

    def request(self, method, path, *, params=None, json=None, timeout=30, binary=False):
        self.open_units.append(self.counting.open_units)
        return super().request(method, path, params=params, json=json, timeout=timeout, binary=binary)


class GmailReadOutsideTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = CountingEngine(routes())
        self.engine.binary = {"content": b"hello", "headers": {"X-Attachment-Total": "5", "X-Attachment-Offset": "0"}}
        self.engine.routes[("GET", path("actions/r1"))] = {"request_id": "r1", "state": "completed"}
        self.rt = rt = runtime(Path(directory.name), FakeHost(self.engine))
        self.counting = counting = CountedDatabase(rt.database)
        rt.database = counting
        self.addCleanup(counting.close)
        self.engine.counting = counting
        self.application = rt.application = Application(counting, rt.registry, policy=AllowPolicy())
        rt.application.gmail = rt.hooks.operations
        self.owner = InvocationContext(Principal(rt.owner, "human"), source="dashboard",
                                       global_capabilities=frozenset({CAPABILITY}))

    def call(self, ctx, operation, arguments=None):
        return self.application.invoke(ctx, operation, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def test_no_gmail_read_asks_the_engine_with_a_database_unit_open(self):
        for name, arguments in OUTSIDE.items():
            result = self.call(self.owner, name, arguments)
            self.assertEqual("ok", result.status, (name, plain(result.error)))
        self.assertEqual(ENGINE_CALLS, len(self.engine.open_units))
        self.assertEqual([0] * ENGINE_CALLS, self.engine.open_units)

    def test_a_caller_without_account_access_is_refused_before_any_engine_call(self):
        stranger_id = new_id()
        with self.rt.database.transaction() as uow:
            uow.repository("principals").insert({"id": stranger_id, "kind": "human", "display_name": "stranger"})
        stranger = InvocationContext(Principal(stranger_id, "human"), source="dashboard",
                                     global_capabilities=frozenset({CAPABILITY}))
        ungranted = replace(self.owner, global_capabilities=frozenset())
        for ctx in (stranger, ungranted):
            result = self.call(ctx, "google_gmail_messages_search", {"q": "x"})
            self.assertEqual((result.status, plain(result.error)["code"]), ("error", "forbidden"))
            with self.rt.database.read() as uow:
                with self.assertRaises(DomainError) as refused_read:
                    self.rt.hooks.operations.read("google_gmail_messages_search", ctx, {"q": "x"}, uow)
            with self.assertRaises(DomainError) as refused_outside:
                self.rt.hooks.operations.read_outside("google_gmail_messages_search", ctx, {"q": "x"})
            self.assertEqual((refused_outside.exception.code, refused_outside.exception.message),
                             (refused_read.exception.code, refused_read.exception.message))
        self.assertEqual([], self.engine.calls)

    def test_the_outside_handler_answers_what_the_read_handler_answers(self):
        for name, arguments in OUTSIDE.items():
            seen = len(self.engine.open_units)
            with self.rt.database.read() as uow:
                before = self.rt.hooks.operations.read(name, self.owner, arguments, uow)
            self.assertTrue(self.engine.open_units[seen:], name)
            self.assertEqual({1}, set(self.engine.open_units[seen:]), name)
            seen = len(self.engine.open_units)
            after = self.rt.hooks.operations.read_outside(name, self.owner, arguments)
            self.assertEqual(before, after, name)
            self.assertTrue(self.engine.open_units[seen:], name)
            self.assertEqual({0}, set(self.engine.open_units[seen:]), name)
        fetched = self.rt.hooks.operations.read_outside("google_gmail_message_get", self.owner, {"message_id": "m1"})
        self.assertEqual((fetched["message"]["id"], fetched["message"]["body"]["content"], fetched["expected_state"]),
                         ("m1", "Table for two", "s1"))

    def test_a_disconnected_account_refuses_an_unknown_receipt_the_same_way_on_both_paths(self):
        # ``read`` refuses a disconnected account before it reads the job row; the outside handler must check in that order
        # too, or an unknown request id could answer with a different error on each path.
        disconnected = GmailOperations(self.rt, FakeHost(self.engine, connection=None))
        arguments = {"request_id": "unknown"}
        with self.rt.database.read() as uow:
            with self.assertRaises(DomainError) as refused_read:
                disconnected.read("google_gmail_receipt_get", self.owner, arguments, uow)
        with self.assertRaises(DomainError) as refused_outside:
            disconnected.read_outside("google_gmail_receipt_get", self.owner, arguments)
        self.assertEqual((refused_outside.exception.code, refused_outside.exception.message),
                         (refused_read.exception.code, refused_read.exception.message))
        self.assertEqual((refused_read.exception.code, refused_read.exception.message),
                         ("operation_unavailable", NOT_CONNECTED))
        self.assertEqual([], self.engine.calls)

    def test_every_gmail_read_names_the_outside_handler(self):
        declared = {name for name in READS if self.rt.registry.get(name).read_outside is not None}
        self.assertEqual(declared, set(READS))


if __name__ == "__main__":
    unittest.main()