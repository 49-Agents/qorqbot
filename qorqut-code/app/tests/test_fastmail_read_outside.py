"""A Fastmail read's engine call runs with the database unit closed, and answers what the read handler answers.

The engine keeps its read unit open while a read handler runs, so a Fastmail read used to hold a pooled connection for its
engine calls. These tests wrap the real ``Database`` and count the units open at any moment; the fake engine records how
many were open when it was asked. Nothing here contacts Fastmail, the email engine or any network.
"""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from qorqut_operations.application import Application
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, new_id, plain

from read_outside_support import AllowPolicy, CountedDatabase
from test_fastmail_support import FakeEngine, FakeHost, message, path, routes, runtime

from qorqut_fastmail.operations import CAPABILITY, READS

# The reads that name the outside handler, with the arguments that make each one ask the engine.
OUTSIDE = {"fastmail_capabilities_get": {}, "fastmail_identities_list": {},
           "fastmail_messages_search": {"q": "x"}, "fastmail_message_get": {"message_id": "m1"}}
# metadata, then identities, messages and one message: every request the four reads make.
ENGINE_CALLS = 7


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


class FastmailReadOutsideTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = CountingEngine(routes())
        self.rt = rt = runtime(Path(directory.name), FakeHost(self.engine))
        self.counting = counting = CountedDatabase(rt.database)
        rt.database = counting
        self.addCleanup(counting.close)
        self.engine.counting = counting
        self.application = rt.application = Application(counting, rt.registry, policy=AllowPolicy())
        rt.application.fastmail = rt.operations
        self.owner = InvocationContext(Principal(rt.owner, "human"), source="dashboard",
                                       global_capabilities=frozenset({CAPABILITY}))

    def call(self, ctx, operation, arguments=None):
        return self.application.invoke(ctx, operation, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def test_no_fastmail_read_asks_the_engine_with_a_database_unit_open(self):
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
            result = self.call(ctx, "fastmail_messages_search", {"q": "x"})
            self.assertEqual((result.status, plain(result.error)["code"]), ("error", "forbidden"))
            with self.rt.database.read() as uow:
                with self.assertRaises(DomainError) as refused_read:
                    self.rt.operations.read("fastmail_messages_search", ctx, {"q": "x"}, uow)
            with self.assertRaises(DomainError) as refused_outside:
                self.rt.operations.read_outside("fastmail_messages_search", ctx, {"q": "x"})
            self.assertEqual((refused_outside.exception.code, refused_outside.exception.message),
                             (refused_read.exception.code, refused_read.exception.message))
        self.assertEqual([], self.engine.calls)

    def test_the_outside_handler_answers_what_the_read_handler_answers(self):
        for name, arguments in OUTSIDE.items():
            seen = len(self.engine.open_units)
            with self.rt.database.read() as uow:
                before = self.rt.operations.read(name, self.owner, arguments, uow)
            self.assertTrue(self.engine.open_units[seen:], name)
            self.assertEqual({1}, set(self.engine.open_units[seen:]), name)
            seen = len(self.engine.open_units)
            after = self.rt.operations.read_outside(name, self.owner, arguments)
            self.assertEqual(before, after, name)
            self.assertTrue(self.engine.open_units[seen:], name)
            self.assertEqual({0}, set(self.engine.open_units[seen:]), name)
        fetched = self.rt.operations.read_outside("fastmail_message_get", self.owner, {"message_id": "m1"})
        self.assertEqual((fetched["message"]["id"], fetched["message"]["body"]["content"], fetched["expected_state"]),
                         ("m1", "Table for two", "s1"))

    def test_only_the_reads_whose_engine_call_needs_no_store_name_the_outside_handler(self):
        declared = {name for name in READS if self.rt.registry.get(name).read_outside is not None}
        self.assertEqual(declared, set(OUTSIDE))


if __name__ == "__main__":
    unittest.main()