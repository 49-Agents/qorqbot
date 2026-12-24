"""The paid-lookup door, and Lookup User buying one lookup through it without ever holding treg's key.

``qorqut.extension_lookups.PaidLookups`` is core's one door: a ready contract extension that requires the provider buys
a lookup from an operation's ``external`` phase; the provider keeps the key, applies its own ceiling and records the
call in ``treg_calls``. Lookup User is the test caller, built as a mutation with ``prepare``, ``external`` and ``apply``.
"""
import json
import logging
import os
from contextlib import contextmanager
import shutil
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.storage.database import ACTIVE_ASSEMBLY, Database as Store

from qorqut import extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.composition.assembly import host_assembly
from qorqut.extension_lookups import FORBIDDEN, NOT_PROVIDED, NOT_READY, SEVERAL, UNREPORTED, PaidLookups
from qorqut.extension_operations import register
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut_agentic import AgenticLayer

# The two packages under test: the built-in treg and the example that buys through it.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "treg" / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "lookupuser" / "code"))

from qorqut_lookupuser import extension as lookupuser  # noqa: E402
from qorqut_treg import config as settings  # noqa: E402
from qorqut_treg import operations  # noqa: E402
from qorqut_treg.operations import BAD_KEY  # noqa: E402
from qorqut_treg.client import Answer, TregClient  # noqa: E402
from qorqut_treg.extension import Treg  # noqa: E402

# The five fields of the door's state answer, always in this order.
STATE_FIELDS = ("provider", "ready", "reason", "balance_usd", "ceiling_usd")

# A made-up value in the shape of a key. It is assembled from words so a secret scanner does not read it as a real one.
KEY = "-".join(("made", "up", "treg", "key", "for", "tests"))
DATA = {"id": "serpstat.google.keywords.volume", "kind": "data", "method": "POST", "name": "Keyword volume",
        "cost": {"usd": 0.0005}}
ACTION = {"id": "x.tweet.create", "kind": "action", "method": "POST", "name": "Post a tweet"}
READ_GET = {"id": "scrape.x.profile", "kind": "data", "method": "GET", "name": "Profile", "cost": {"usd": 0.002}}
TOOLS = {entry["id"]: entry for entry in (DATA, ACTION, READ_GET)}
BOUGHT = {"tool_id": DATA["id"], "ok": True, "status": 200, "cost_usd": 0.0005, "call_id": "call-1",
          "served_by": "serpstat", "upstream_failed": None, "refused": None, "error": None, "body": {"rows": [1, 2]},
          "truncated": False}


class Entry:
    """An installed extension as the registry reports it: the fields the door reads."""

    def __init__(self, ext_id, *, status="ready", requires=(), manifest=True):
        self.id, self.status = ext_id, status
        self.manifest = NS(requires_extensions=tuple(requires)) if manifest else None


class Registry:
    """The parts of ``ExtensionRegistry`` the door and a fixture's install use."""

    def __init__(self, entries=(), *, loaded=None):
        self.entries = {entry.id: entry for entry in entries}
        self.loaded = frozenset(self.entries if loaded is None else loaded)
        self.descriptors = []

    def get(self, ext_id):
        if ext_id not in self.entries:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        return self.entries[ext_id]

    def register(self, descriptor):
        self.descriptors.append(descriptor)


class DoorTest(unittest.TestCase):
    def setUp(self):
        self.bought = []
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.door = PaidLookups(self.registry).provide("treg", self.provider)
        self.context = NS(agent_id="agent-1")

    def provider(self, context, *, extension, tool_id, params, max_cost_usd=None):
        self.bought.append((context, extension, tool_id, params, max_cost_usd))
        return dict(BOUGHT)

    def refused(self, code, *args, **kwargs):
        with self.assertRaises(DomainError) as caught:
            self.door.buy(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_a_ready_caller_that_requires_the_provider_buys_through_it(self):
        result = self.door.buy(self.context, extension="lookupuser", tool_id=DATA["id"], params={"keywords": ["seo"]},
                               max_cost_usd=0.05)
        self.assertEqual(result, BOUGHT)
        self.assertEqual(self.bought, [(self.context, "lookupuser", DATA["id"], {"keywords": ["seo"]}, 0.05)])

    def test_a_caller_that_is_not_a_loaded_ready_contract_extension_requiring_it_is_refused(self):
        cases = {
            "not installed": (Registry([Entry("treg")]), "lookupuser"),
            "not set up": (Registry([Entry("treg"), Entry("lookupuser", status="not_set_up", requires=["treg"])]),
                           "lookupuser"),
            "not loaded": (Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])], loaded={"treg"}),
                           "lookupuser"),
            "requires another": (Registry([Entry("treg"), Entry("lookupuser", requires=["someone"])]), "lookupuser"),
            "no manifest": (Registry([Entry("treg"), Entry("lookupuser", manifest=False)]), "lookupuser"),
        }
        for label, (registry, caller) in cases.items():
            with self.subTest(label):
                door = PaidLookups(registry).provide("treg", self.provider)
                with self.assertRaises(DomainError) as caught:
                    door.buy(self.context, extension=caller, tool_id=DATA["id"], params={})
                self.assertEqual((caught.exception.code, caught.exception.message), ("forbidden", FORBIDDEN))
        self.assertEqual(self.bought, [])

    def test_a_provider_that_is_not_ready_is_refused_with_one_fixed_sentence(self):
        registry = Registry([Entry("treg", status="not_set_up"), Entry("lookupuser", requires=["treg"])])
        door = PaidLookups(registry).provide("treg", self.provider)
        with self.assertRaises(DomainError) as caught:
            door.buy(self.context, extension="lookupuser", tool_id=DATA["id"], params={})
        self.assertEqual((caught.exception.code, caught.exception.message), ("operation_unavailable", NOT_READY))
        self.assertEqual(self.bought, [])

    def test_the_provider_is_looked_up_when_a_lookup_is_bought_not_when_either_side_installs(self):
        # treg offers the door before any caller exists; the caller appears in the registry afterwards.
        registry = Registry([Entry("treg")])
        door = PaidLookups(registry).provide("treg", self.provider)
        registry.entries["lookupuser"] = Entry("lookupuser", requires=["treg"])
        registry.loaded = frozenset({"treg", "lookupuser"})
        self.assertEqual(door.buy(self.context, extension="lookupuser", tool_id=DATA["id"], params={}), BOUGHT)

    def test_there_is_one_provider_per_id(self):
        self.door.provide("another", self.provider)
        with self.assertRaises(DomainError) as caught:
            self.door.provide("treg", self.provider)
        self.assertEqual(caught.exception.code, "invalid_installation")

    def test_a_missing_provider_is_refused_and_nothing_is_bought(self):
        door = PaidLookups(Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])]))
        with self.assertRaises(DomainError) as caught:
            door.buy(self.context, extension="lookupuser", tool_id=DATA["id"], params={})
        self.assertEqual(caught.exception.code, "operation_unavailable")


class DoorStateTest(unittest.TestCase):
    """The door's ``state``: one answer of five fields, and nothing bought."""

    def setUp(self):
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.context = NS(agent_id="agent-1")
        self.asked, self.bought = [], []

    def provider(self, context, *, extension, tool_id, params, max_cost_usd=None):
        self.bought.append((context, extension, tool_id, params, max_cost_usd))
        return dict(BOUGHT)

    def provider_state(self, context):
        self.asked.append(context)
        return {"ready": True, "reason": None, "balance_usd": 4.2, "ceiling_usd": 0.1}

    def assert_state(self, answer, provider, ready, reason, balance_usd, ceiling_usd):
        self.assertEqual(tuple(answer), STATE_FIELDS)
        self.assertEqual(answer, {"provider": provider, "ready": ready, "reason": reason, "balance_usd": balance_usd,
                                  "ceiling_usd": ceiling_usd})
        self.assertEqual(self.bought, [])

    def test_with_no_provider_it_answers_not_provided_and_asks_nothing(self):
        door = PaidLookups(self.registry)
        self.assert_state(door.state(self.context, extension="lookupuser"), None, False, NOT_PROVIDED, None, None)
        self.assertEqual(self.asked, [])

    def test_with_several_providers_it_answers_several_and_chooses_none(self):
        door = PaidLookups(self.registry)
        door.provide("treg", self.provider, state=self.provider_state)
        door.provide("another", self.provider, state=self.provider_state)
        self.assert_state(door.state(self.context, extension="lookupuser"), None, False, SEVERAL, None, None)
        self.assertEqual(self.asked, [])

    def test_a_caller_that_is_not_a_loaded_ready_contract_extension_requiring_it_is_refused(self):
        cases = {
            "not installed": (Registry([Entry("treg")]), "lookupuser"),
            "not set up": (Registry([Entry("treg"), Entry("lookupuser", status="not_set_up", requires=["treg"])]),
                           "lookupuser"),
            "not loaded": (Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])], loaded={"treg"}),
                           "lookupuser"),
            "requires another": (Registry([Entry("treg"), Entry("lookupuser", requires=["someone"])]), "lookupuser"),
            "no manifest": (Registry([Entry("treg"), Entry("lookupuser", manifest=False)]), "lookupuser"),
        }
        for label, (registry, caller) in cases.items():
            with self.subTest(label):
                door = PaidLookups(registry).provide("treg", self.provider, state=self.provider_state)
                with self.assertRaises(DomainError) as caught:
                    door.state(self.context, extension=caller)
                self.assertEqual((caught.exception.code, caught.exception.message), ("forbidden", FORBIDDEN))
        self.assertEqual((self.bought, self.asked), ([], []))

    def test_a_provider_that_is_not_ready_or_missing_names_its_id_and_asks_nothing(self):
        cases = {"not ready": Registry([Entry("treg", status="not_set_up"), Entry("lookupuser", requires=["treg"])]),
                 "missing": Registry([Entry("lookupuser", requires=["treg"])])}
        for label, registry in cases.items():
            with self.subTest(label):
                door = PaidLookups(registry).provide("treg", self.provider, state=self.provider_state)
                self.assert_state(door.state(self.context, extension="lookupuser"), "treg", False, NOT_READY, None,
                                  None)
                self.assertEqual(self.asked, [])

    def test_a_provider_without_a_state_callable_answers_ready_and_nothing_else(self):
        door = PaidLookups(self.registry).provide("treg", self.provider)
        self.assert_state(door.state(self.context, extension="lookupuser"), "treg", True, None, None, None)

    def test_the_providers_report_is_asked_and_adds_the_provider(self):
        door = PaidLookups(self.registry).provide("treg", self.provider, state=self.provider_state)
        self.assert_state(door.state(self.context, extension="lookupuser"), "treg", True, None, 4.2, 0.1)
        self.assertEqual(self.asked, [self.context])

    def test_only_the_four_reported_fields_are_taken_and_ready_is_read_as_true_or_false(self):
        def sparse(context):
            return {"extra": "left out", "provider": "not the door's"}
        door = PaidLookups(self.registry).provide("treg", self.provider, state=sparse)
        self.assert_state(door.state(self.context, extension="lookupuser"), "treg", False, None, None, None)

        def not_ready(context):
            return {"ready": 0, "reason": "no funds", "balance_usd": 0, "ceiling_usd": 0.05}
        door = PaidLookups(Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])]))
        door.provide("treg", self.provider, state=not_ready)
        self.assert_state(door.state(self.context, extension="lookupuser"), "treg", False, "no funds", 0, 0.05)

    def test_an_answer_that_is_not_a_mapping_is_refused_with_one_fixed_sentence(self):
        for reported in ([], "ready", None, 5):
            with self.subTest(reported=reported):
                door = PaidLookups(self.registry).provide("treg", self.provider,
                                                          state=lambda context, value=reported: value)
                with self.assertRaises(DomainError) as caught:
                    door.state(self.context, extension="lookupuser")
                self.assertEqual((caught.exception.code, caught.exception.message), ("operation_unavailable", UNREPORTED))
        self.assertEqual(self.bought, [])

    def test_provide_refuses_a_state_that_is_not_callable(self):
        for state in ("x", 5, True):
            with self.subTest(state=state):
                with self.assertRaises(DomainError) as caught:
                    PaidLookups(self.registry).provide("treg", self.provider, state=state)
                self.assertEqual(caught.exception.code, "invalid_installation")
        door = PaidLookups(self.registry)
        with self.assertRaises(DomainError):
            door.provide("treg", self.provider, state="x")
        self.assert_state(door.state(self.context, extension="lookupuser"), None, False, NOT_PROVIDED, None, None)


class Client:
    """treg's requests, replaced: no send ever reaches the network."""

    def __init__(self):
        self.calls, self.tool_reads = [], []
        self.accounts, self.balances = [], []
        self.answer = Answer(200, {"x-treg-cost-micro": "500", "x-treg-call-id": "call-1",
                                   "x-treg-served-by": "serpstat"}, {"rows": [1, 2]})
        self.failure = None
        self.refuse_key = False
        self.balance_failure = None

    def tool(self, tool_id):
        self.tool_reads.append(tool_id)
        entry = TOOLS.get(tool_id)
        return None if entry is None else {"endpoint": entry}

    def call(self, tool_id, method, params, *, key, ceiling_usd):
        if self.failure is not None:
            raise self.failure
        self.calls.append(NS(tool_id=tool_id, method=method, params=params, key=key, ceiling=ceiling_usd))
        return self.answer

    def account(self, key):
        self.accounts.append(key)
        if self.refuse_key:
            raise DomainError("invalid_key", "treg did not accept this key")

    def balance(self, key):
        self.account(key)
        self.balances.append(key)
        if self.balance_failure is not None:
            raise self.balance_failure
        return {"balance_usd": 4.2}


class Database:
    """A store holding treg's table, with its transactions; ``fail`` makes every record attempt fail."""

    def __init__(self):
        self.connection = sqlite3.connect(":memory:", isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(operations.CALLS_STATEMENTS[0])
        self.fail = False

    @contextmanager
    def transaction(self, operation=None):
        if self.fail:
            raise OSError("the store is not writable")
        self.connection.execute("BEGIN")
        try:
            yield NS(connection=self.connection)
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        self.connection.execute("COMMIT")

    def rows(self):
        return [dict(row) for row in self.connection.execute("SELECT * FROM treg_calls ORDER BY at, id")]


class TregPaidTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "instance"
        (self.root / "config").mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.client = Client()
        self.database = Database()
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.door = PaidLookups(self.registry)
        self.runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, resolver=None,
                          database=self.database, paid_lookups=self.door,
                          extension_private=lambda ext_id: PrivateFolder(self.root, ext_id))
        self.extension = Treg(client=self.client)
        self.extension.install(self.runtime)
        self.extension.folder.write("setup.json", b'{"key": "' + KEY.encode() + b'"}')
        self.context = NS(agent_id="agent-1")

    def buy(self, *, tool_id=DATA["id"], params=None, max_cost_usd=None):
        return self.extension.operations.paid(self.context, extension="lookupuser", tool_id=tool_id,
                                              params=params, max_cost_usd=max_cost_usd)

    def state(self):
        return self.door.state(self.context, extension="lookupuser")

    def assert_state(self, answer, ready, reason, balance_usd, ceiling_usd):
        self.assertEqual(tuple(answer), STATE_FIELDS)
        self.assertEqual(answer, {"provider": "treg", "ready": ready, "reason": reason, "balance_usd": balance_usd,
                                  "ceiling_usd": ceiling_usd})
        self.assertEqual((self.client.calls, self.database.rows()), ([], []))

    def test_a_bought_lookup_is_answered_in_full_and_recorded_without_inputs_or_answer(self):
        result = self.buy(params={"keywords": ["seo"]})
        self.assertEqual(result, {**BOUGHT, "body": {"rows": [1, 2]}})
        self.assertEqual(set(result), {"tool_id", "ok", "status", "cost_usd", "call_id", "served_by", "upstream_failed",
                                       "refused", "error", "body", "truncated"})
        call = self.client.calls[0]
        self.assertEqual((call.tool_id, call.method, call.params, call.key, call.ceiling),
                         (DATA["id"], "POST", {"keywords": ["seo"]}, KEY, 1.0))
        [row] = self.database.rows()
        self.assertEqual({key: row[key] for key in ("extension", "agent_id", "tool_id", "ceiling_usd", "cost_usd",
                                                    "status", "ok", "call_id")},
                         {"extension": "lookupuser", "agent_id": "agent-1", "tool_id": DATA["id"], "ceiling_usd": 1.0,
                          "cost_usd": 0.0005, "status": 200, "ok": 1, "call_id": "call-1"})
        self.assertNotIn("seo", str(row))
        self.assertNotIn("rows", str(row))
        # treg_lookup itself stays unrecorded, as it was.
        self.extension.operations.lookup({"tool_id": DATA["id"], "params": {}})
        self.assertEqual(len(self.database.rows()), 1)

    def test_the_door_checks_its_inputs_before_it_reads_the_key_or_the_catalogue(self):
        self.extension.folder.remove("setup.json")       # a key read would answer NOT_SET_UP instead
        for kwargs in ({"max_cost_usd": 0}, {"max_cost_usd": -0.01}, {"max_cost_usd": "0.05"},
                       {"max_cost_usd": True}, {"tool_id": ""}, {"tool_id": 5}, {"params": "x"}):
            with self.subTest(kwargs):
                with self.assertRaises(DomainError) as caught:
                    self.buy(**kwargs)
                self.assertEqual((caught.exception.code, caught.exception.message),
                                 ("validation_error", operations.DOOR_INPUT))
        self.assertEqual((self.client.calls, self.client.tool_reads, self.database.rows()), ([], [], []))
        # With valid inputs the key is read again, and its absence is the answer.
        with self.assertRaises(DomainError) as caught:
            self.buy()
        self.assertEqual(caught.exception.message, operations.NOT_SET_UP)

    def test_the_input_check_takes_an_object_a_list_or_nothing_and_refuses_text(self):
        for params in ({}, [], [{"keywords": ["seo"]}], None):
            operations._door_input(DATA["id"], params, None)
        for params in ("x", 5, True):
            with self.assertRaises(DomainError) as caught:
                operations._door_input(DATA["id"], params, None)
            self.assertEqual((caught.exception.code, caught.exception.message),
                             ("validation_error", operations.DOOR_INPUT))

    def test_the_input_check_takes_a_tuple_of_inputs(self):
        # The engine hands an operation its arguments frozen, and a frozen list is a tuple.
        for params in ((), ({"keywords": ["seo"]},)):
            operations._door_input(DATA["id"], params, None)

    def test_a_frozen_list_is_sent_as_a_list_and_the_call_is_recorded(self):
        self.buy(params=({"keywords": ["seo"]},))
        self.assertEqual(self.client.calls[0].params, [{"keywords": ["seo"]}])
        [row] = self.database.rows()
        self.assertEqual((row["tool_id"], row["status"]), (DATA["id"], 200))

    def test_a_tuple_on_a_get_tool_is_refused_and_nothing_is_sent_or_recorded(self):
        with self.assertRaises(DomainError) as caught:
            self.buy(tool_id=READ_GET["id"], params=({"q": "x"},))
        self.assertEqual((caught.exception.code, caught.exception.message),
                         ("validation_error", operations.GET_TAKES_AN_OBJECT))
        self.assertEqual((self.client.calls, self.database.rows()), ([], []))

    def test_a_list_is_sent_as_it_is_and_the_call_is_recorded(self):
        sent = [{"keywords": ["seo"], "location_code": 2840}]
        self.buy(params=sent)
        self.assertEqual(self.client.calls[0].params, sent)
        [row] = self.database.rows()
        self.assertEqual((row["tool_id"], row["status"]), (DATA["id"], 200))

    def test_a_list_on_a_get_tool_is_refused_and_nothing_is_sent_or_recorded(self):
        with self.assertRaises(DomainError) as caught:
            self.buy(tool_id=READ_GET["id"], params=[{"q": "x"}])
        self.assertEqual((caught.exception.code, caught.exception.message),
                         ("validation_error", operations.GET_TAKES_AN_OBJECT))
        self.assertEqual((self.client.calls, self.database.rows()), ([], []))

    def test_the_answer_names_an_upstream_failure_with_the_headers_text_or_none(self):
        self.assertIsNone(self.buy()["upstream_failed"])
        self.client.answer = Answer(200, {"x-treg-cost-micro": "500",
                                          "x-treg-upstream-failed": "tasks.0.status_code=40501"}, {"tasks": []})
        self.assertEqual(self.buy()["upstream_failed"], "tasks.0.status_code=40501")
        # treg_lookup's own result is unchanged.
        self.assertNotIn("upstream_failed", self.extension.operations.lookup({"tool_id": DATA["id"], "params": {}}))

    def test_the_ceiling_is_the_lower_of_tregs_and_the_callers(self):
        self.extension.folder.write("settings.json", b'{"lookup_ceiling_usd": 0.25}')
        self.buy(max_cost_usd=0.05)
        self.buy(max_cost_usd=0.9)
        self.buy()
        self.assertEqual([call.ceiling for call in self.client.calls], [0.05, 0.25, 0.25])
        self.assertEqual([row["ceiling_usd"] for row in self.database.rows()], [0.05, 0.25, 0.25])

    def test_tregs_refusals_are_kinds_and_a_refused_key_is_an_unavailable_operation(self):
        cases = ((Answer(402, {"x-treg-error": "1"}, {"error": "route_max_cost"}), "over_ceiling"),
                 (Answer(402, {"x-treg-error": "1"}, {"detail": {"error": "insufficient_balance"}}), "no_funds"),
                 (Answer(400, {"x-treg-error": "1"}, {"error": "bad_request"}), "other"),
                 (Answer(401, {}, {"message": "profile is private"}), None))
        for answer, refused in cases:
            with self.subTest(refused=refused, status=answer.status):
                self.client.answer = answer
                result = self.buy()
                self.assertEqual(result["refused"], refused)
                self.assertEqual(result["body"], answer.body)
                [row] = self.database.rows()[-1:]
                self.assertEqual((row["status"], row["ok"]), (answer.status, int(answer.ok)))
        self.client.answer = Answer(401, {"x-treg-error": "1"}, {"error": "invalid_token"})
        with self.assertRaises(DomainError) as caught:
            self.buy()
        self.assertEqual((caught.exception.code, caught.exception.message), ("operation_unavailable", BAD_KEY))
        self.assertEqual(self.database.rows()[-1]["status"], 401)       # the call was sent, so it is recorded

    def test_a_queued_task_another_key_posted_is_answered_with_tregs_word_for_it_and_recorded(self):
        body = {"detail": {"error": "async_resource_not_owned",
                           "message": "this async task or result is not available to the current team"}}
        self.client.answer = Answer(403, {"x-treg-error": "1"}, body)
        result = self.buy()
        self.assertEqual((result["refused"], result["status"], result["error"], result["body"]),
                         ("other", 403, "async_resource_not_owned", body))
        [row] = self.database.rows()
        self.assertEqual((row["extension"], row["tool_id"], row["status"], row["ok"]),
                         ("lookupuser", DATA["id"], 403, 0))

    def test_the_answer_names_the_providers_word_for_a_refusal_and_none_otherwise(self):
        self.assertIsNone(self.buy()["error"])
        cases = ((Answer(402, {"x-treg-error": "1"}, {"error": "route_max_cost"}), "over_ceiling", "route_max_cost"),
                 (Answer(402, {"x-treg-error": "1"}, {"detail": {"error": "funds_required"}}), "no_funds",
                  "funds_required"))
        for answer, refused, error in cases:
            with self.subTest(refused=refused):
                self.client.answer = answer
                result = self.buy()
                self.assertEqual((result["refused"], result["error"]), (refused, error))

    def test_an_answer_larger_than_the_client_reads_has_no_body(self):
        self.client.answer = Answer(200, {"x-treg-cost-micro": "1000"}, "x" * 100, truncated=True)
        result = self.buy()
        self.assertEqual((result["body"], result["truncated"], result["cost_usd"]), (None, True, 0.001))
        self.assertEqual(len(self.database.rows()), 1)

    def test_a_call_that_was_tried_and_not_answered_is_recorded_with_no_status(self):
        self.client.failure = DomainError("operation_unavailable", "treg could not be reached. Try again in a moment.")
        with self.assertRaises(DomainError):
            self.buy()
        [row] = self.database.rows()
        self.assertEqual((row["extension"], row["agent_id"], row["tool_id"], row["ceiling_usd"], row["status"],
                          row["ok"], row["cost_usd"], row["call_id"]),
                         ("lookupuser", "agent-1", DATA["id"], 1.0, None, None, None, None))

    def test_a_refusal_before_anything_is_sent_is_not_recorded(self):
        self.extension.folder.remove("setup.json")
        with self.assertRaises(DomainError) as caught:
            self.buy()
        self.assertEqual(caught.exception.message, operations.NOT_SET_UP)
        self.extension.folder.write("setup.json", b'{"key": "' + KEY.encode() + b'"}')
        with self.assertRaises(DomainError) as caught:
            self.buy(tool_id=ACTION["id"])
        self.assertEqual(caught.exception.code, "forbidden")
        with self.assertRaises(DomainError) as caught:
            self.buy(params={"blob": "x" * (operations.MAX_PARAMS_BYTES + 1)})
        self.assertEqual(caught.exception.code, "validation_error")
        self.assertEqual(self.database.rows(), [])

    def test_a_record_that_cannot_be_written_does_not_lose_the_answer(self):
        self.database.fail = True
        with self.assertLogs("qorqut_treg.operations", "WARNING") as logs:
            result = self.buy()
        self.assertEqual(result["status"], 200)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("treg_call_not_recorded error=OSError", logs.output[0])

    def test_state_without_a_saved_key_is_not_set_up_and_asks_treg_nothing(self):
        self.extension.folder.remove("setup.json")
        self.assert_state(self.state(), False, operations.NOT_SET_UP, None, None)
        self.assertEqual((self.client.accounts, self.client.balances), ([], []))

    def test_state_with_a_ceiling_that_cannot_be_read_reports_it_and_does_not_ask_the_balance(self):
        self.extension.folder.write("settings.json", b"not settings")
        self.assert_state(self.state(), False, settings.INVALID, None, None)
        self.assertEqual((self.client.accounts, self.client.balances), ([], []))

    def test_state_with_a_key_treg_refuses_is_bad_key_with_the_ceiling(self):
        self.client.refuse_key = True
        self.assert_state(self.state(), False, BAD_KEY, None, 1.0)
        self.assertEqual(self.client.balances, [])

    def test_state_with_a_balance_that_cannot_be_read_is_ready_with_the_error_and_the_ceiling(self):
        for message in ("treg could not be reached. Try again in a moment.",
                        "treg did not report the balance. Try again in a moment."):
            with self.subTest(message=message):
                self.client.balance_failure = DomainError("operation_unavailable", message)
                self.assert_state(self.state(), True, message, None, 1.0)
                self.assertEqual(self.client.balances, [KEY])
                self.client.balances.clear()

    def test_state_with_a_readable_balance_answers_it_and_the_ceiling(self):
        self.assert_state(self.state(), True, None, 4.2, 1.0)
        self.assertEqual((self.client.accounts, self.client.balances), ([KEY], [KEY]))


class ServiceClient(Client):
    """treg's client as a background service meets it: every buying thread waits inside ``call`` until ``parties`` of
    them are there, so the test proves they are in the client at the same moment without sleeping, and each answer
    carries a call id and a body made from that call's own inputs."""

    def __init__(self, parties=10):
        super().__init__()
        self.barrier = threading.Barrier(parties)
        self.broken = False

    def call(self, tool_id, method, params, *, key, ceiling_usd):
        self.calls.append(NS(tool_id=tool_id, method=method, params=params, key=key, ceiling=ceiling_usd))
        try:
            self.barrier.wait(timeout=20)
        except threading.BrokenBarrierError:
            self.broken = True
            raise
        return Answer(200, {"x-treg-cost-micro": "500", "x-treg-call-id": f"call-{params['n']}",
                            "x-treg-served-by": "serpstat"}, dict(params))


class DoorFromAServiceTest(unittest.TestCase):
    """The door bought from a background service, on a real store: ten threads buy at once, each purchase is answered
    and recorded on its own, and the context a service passes names the agent whose tool call started the work and
    nothing else the door or its provider reads."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "instance"
        (self.root / "config").mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.store = Store(self.root / "store.sqlite3", assembly=host_assembly(ChangeFeed(), tables=()))
        self.store.initialize_target()
        self.addCleanup(self.store.close)
        with self.store.transaction() as uow:
            uow.connection.execute(operations.CALLS_STATEMENTS[0])
        self.client = ServiceClient()
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.door = PaidLookups(self.registry)
        runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, resolver=None, database=self.store,
                     paid_lookups=self.door, extension_private=lambda ext_id: PrivateFolder(self.root, ext_id))
        self.treg = Treg(client=self.client)
        self.treg.install(runtime)
        self.treg.folder.write("setup.json", b'{"key": "' + KEY.encode() + b'"}')

    def rows(self):
        with self.store.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                f"SELECT * FROM {operations.CALLS_TABLE} ORDER BY at, id")]

    def buy(self, context, params):
        return self.door.buy(context, extension="lookupuser", tool_id=DATA["id"], params=params)

    def test_ten_threads_buy_at_once_and_each_is_answered_and_recorded(self):
        answers, raised = {}, []

        def buy_one(n):
            try:
                answers[n] = self.buy(NS(agent_id="agent-7"), {"n": n})
            except Exception as problem:      # noqa: BLE001 - the test reports any failure a buying thread met
                raised.append((n, repr(problem)))

        threads = [threading.Thread(target=buy_one, args=(n,)) for n in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(raised, [])
        self.assertFalse(self.client.broken)
        self.assertEqual(len(answers), 10)
        self.assertEqual({n: (answer["ok"], answer["call_id"], answer["body"]) for n, answer in answers.items()},
                         {n: (True, f"call-{n}", {"n": n}) for n in range(10)})
        rows = self.rows()
        self.assertEqual(len(rows), 10)
        self.assertEqual(sorted(row["call_id"] for row in rows), sorted(f"call-{n}" for n in range(10)))
        self.assertEqual({(row["extension"], row["agent_id"], row["ok"], row["cost_usd"]) for row in rows},
                         {("lookupuser", "agent-7", 1, 0.0005)})

    def test_a_service_context_names_the_agent_and_nothing_else(self):
        self.client.barrier = threading.Barrier(1)
        named = self.buy(NS(agent_id="agent-9"), {"n": 1})
        self.assertEqual([row["agent_id"] for row in self.rows()], ["agent-9"])
        unnamed = self.buy(NS(agent_id=None), {"n": 2})
        self.assertEqual([row["agent_id"] for row in self.rows()], ["agent-9", None])
        self.assertEqual((named["ok"], unnamed["ok"], named["refused"], unnamed["refused"]), (True, True, None, None))
        self.assertEqual(set(named), set(unnamed))

    def test_state_takes_the_same_context(self):
        answer = self.door.state(NS(agent_id="agent-9"), extension="lookupuser")
        self.assertEqual(tuple(answer), STATE_FIELDS)
        self.assertEqual(answer, {"provider": "treg", "ready": True, "reason": None, "balance_usd": 4.2,
                                  "ceiling_usd": 1.0})
        self.assertEqual(self.rows(), [])


class LookupUserTest(unittest.TestCase):
    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "lookupuser"

    def setUp(self):
        self.bought, self.asked = [], []
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.door = PaidLookups(self.registry).provide("treg", self.provider, state=self.provider_state)
        self.runtime = NS(registry=self.registry, paid_lookups=self.door)
        self.extension = lookupuser.create()
        self.extension.install(self.runtime)
        self.descriptors = {descriptor.name: descriptor for descriptor in self.registry.descriptors}
        self.descriptor = self.descriptors[lookupuser.FETCH]
        self.context = NS(principal_id=new_id(), project_id=None, agent_id=new_id(), review_project_id=None)
        assembly = ACTIVE_ASSEMBLY.set(NS(tables={}))
        self.addCleanup(ACTIVE_ASSEMBLY.reset, assembly)

    def provider(self, context, *, extension, tool_id, params, max_cost_usd=None):
        self.bought.append((extension, tool_id, params, max_cost_usd))
        return dict(BOUGHT)

    def provider_state(self, context):
        self.asked.append(context)
        return {"ready": True, "reason": None, "balance_usd": 4.2, "ceiling_usd": 0.1}

    def prepare(self, args):
        return self.extension.prepare(self.context, args, None, None)

    def test_the_manifest_requires_treg_and_needs_no_set_up(self):
        from qorqut.extension_contract import load_manifest
        manifest = load_manifest(self.FIXTURE)
        self.assertEqual((manifest.id, manifest.delivery), ("lookupuser", "downloadable"))
        self.assertEqual(manifest.requires_extensions, ("treg",))
        self.assertEqual(manifest.factory, "qorqut_lookupuser.extension:create")
        self.assertEqual(self.extension.setup_handler(), None)

    def test_it_buys_one_lookup_and_answers_its_cost_and_whether_it_worked(self):
        plan = self.prepare({"tool_id": DATA["id"], "params": {"keywords": ["seo"]}})
        self.extension.external(self.context, plan)
        self.assertEqual(self.bought, [("lookupuser", DATA["id"], {"keywords": ["seo"]}, None)])
        self.assertEqual(self.extension.apply(self.context, plan, None),
                         {"tool_id": DATA["id"], "ok": True, "cost_usd": 0.0005})
        self.assertEqual(self.descriptor.name, "lookupuser_fetch")
        self.assertEqual((self.descriptor.effect_kind, self.descriptor.supports_signoff), ("records", False))

    def test_the_door_leaves_the_extension_holding_no_key_and_no_answer(self):
        plan = self.prepare({"tool_id": DATA["id"]})
        self.extension.external(self.context, plan)
        self.assertFalse([name for name in vars(self.extension) if "key" in name.lower()])
        self.assertNotIn("body", self.extension.apply(self.context, plan, None))

    def test_a_refused_buy_does_not_reach_apply(self):
        self.door.registry.entries["treg"].status = "not_set_up"
        plan = self.prepare({"tool_id": DATA["id"]})
        with self.assertRaises(DomainError) as caught:
            self.extension.external(self.context, plan)
        self.assertEqual(caught.exception.code, "operation_unavailable")
        with self.assertRaises(DomainError) as caught:
            self.extension.apply(self.context, plan, None)
        self.assertEqual(caught.exception.code, "operation_failed")
        self.assertEqual(self.bought, [])

    def test_the_catalog_and_the_docstring_name_the_state_tool(self):
        [contribution] = self.extension.catalog()
        self.assertEqual([(entry.name, entry.effect_kind) for entry in contribution.entries],
                         [(lookupuser.FETCH, "records"), (lookupuser.STATE, "read")])
        self.assertIn(lookupuser.STATE, lookupuser.__doc__)

    def test_lookupuser_state_is_a_global_read_answering_the_five_fields_with_the_balance(self):
        state = self.descriptors[lookupuser.STATE]
        self.assertEqual((state.effect_kind, state.supports_signoff, state.external_read, state.default_mode),
                         ("read", False, True, "allow"))
        self.assertEqual((set(state.scope_kinds), state.global_capability, set(state.exposure)),
                         ({"global"}, "read_global_context", set(lookupuser.EXPOSURE)))
        self.assertEqual(state.input_schema["type"], "object")
        self.assertFalse(state.input_schema["properties"])
        self.assertFalse(state.input_schema["required"])
        answer = state.read(self.context, {"scope": "global"}, None, None)
        self.assertEqual(tuple(answer), STATE_FIELDS)
        self.assertEqual(answer, {"provider": "treg", "ready": True, "reason": None, "balance_usd": 4.2,
                                  "ceiling_usd": 0.1})
        self.assertEqual((self.bought, self.asked), ([], [self.context]))


class ChainTest(unittest.TestCase):
    """Lookup User buys through the real door from the real treg provider: one request, one answer, one record."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "instance"
        (self.root / "config").mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.client = Client()
        self.database = Database()
        self.registry = Registry([Entry("treg"), Entry("lookupuser", requires=["treg"])])
        self.door = PaidLookups(self.registry)
        self.runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, resolver=None,
                          database=self.database, paid_lookups=self.door,
                          extension_private=lambda ext_id: PrivateFolder(self.root, ext_id))
        self.treg = Treg(client=self.client)
        self.treg.install(self.runtime)
        self.treg.folder.write("setup.json", b'{"key": "' + KEY.encode() + b'"}')
        self.user = lookupuser.create()
        self.user.install(self.runtime)
        self.context = NS(principal_id=new_id(), project_id=None, agent_id=new_id(), review_project_id=None)
        assembly = ACTIVE_ASSEMBLY.set(NS(tables={}))
        self.addCleanup(ACTIVE_ASSEMBLY.reset, assembly)

    def test_one_lookup_is_bought_recorded_and_answered_with_its_cost(self):
        plan = self.user.prepare(self.context, {"tool_id": DATA["id"], "params": {"keywords": ["seo"]}}, None, None)
        self.user.external(self.context, plan)
        self.assertEqual(self.user.apply(self.context, plan, None),
                         {"tool_id": DATA["id"], "ok": True, "cost_usd": 0.0005})
        call = self.client.calls[0]
        self.assertEqual((call.tool_id, call.params, call.key, call.ceiling),
                         (DATA["id"], {"keywords": ["seo"]}, KEY, 1.0))
        [row] = self.database.rows()
        self.assertEqual((row["extension"], row["agent_id"], row["tool_id"], row["ceiling_usd"], row["status"]),
                         ("lookupuser", self.context.agent_id, DATA["id"], 1.0, 200))

    def test_a_refused_provider_stops_the_caller_before_it_sends_anything(self):
        self.registry.entries["treg"].status = "not_set_up"
        plan = self.user.prepare(self.context, {"tool_id": DATA["id"]}, None, None)
        with self.assertRaises(DomainError) as caught:
            self.user.external(self.context, plan)
        self.assertEqual(caught.exception.code, "operation_unavailable")
        self.assertEqual((self.client.calls, self.database.rows()), ([], []))


# -- Ordubashy's key hand-in, and the door, on one installation -----------------------------------------------------

TREG_FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "treg"
LOOKUPUSER_FOLDER = Path(__file__).resolve().parent / "fixtures" / "extension-contract" / "lookupuser"
APP_VERSION = "1.7.0"


class KeyHandInTest(unittest.TestCase):
    """The two pieces on one installation: Ordubashy reads the built-in treg's guide and hands its key in with
    ``extensions_setup``, and the paid-lookup door then answers that Lookup User can buy a lookup. treg's own client runs
    with the one function that reaches the network replaced, so nothing leaves the test, and the key is looked for
    everywhere the hand-in's own tests look."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from private_thread_runtime import build_runtime

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        app = self.root / "source" / "qorqut-code" / "app"
        app.mkdir(parents=True)
        self.paths = InstancePaths(self.root / "instance", {"app": app})
        shutil.copytree(TREG_FOLDER, app.parent / "extensions" / "treg")     # the built-in folder, as a download has it
        shutil.copytree(LOOKUPUSER_FOLDER, self.paths.installed_extensions / "lookupuser")
        self.runtime = build_runtime(self.root)
        self.addCleanup(self.runtime.database.close)
        self.layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                             attribution_source="host_authenticated")
        # treg's own client, with ``send`` replaced: the account check of a hand-in and the door's balance read answer
        # here, and no request is made.
        self.requests = []
        answers = {"/auth/me": {"org_id": 7, "org": "team"}, "/orgs/7/balance": {"balance_micro": 4_200_000}}

        def send(method, path, **options):
            self.requests.append(NS(method=method, path=path, **options))
            return Answer(200, {}, answers[path])
        self.treg = Treg(client=TregClient(send))
        self.user = lookupuser.create()
        self.found = registry.ExtensionRegistry(
            registry.discover(self.paths, selected=(), app_version=APP_VERSION, platform="linux"),
            changes=self.runtime.database.assembly.change_publisher,
            code={"treg": registry.Loaded(self.treg, (), TREG_FOLDER),
                  "lookupuser": registry.Loaded(self.user, (), LOOKUPUSER_FOLDER)})
        self.assertEqual([(item.id, item.findings) for item in self.found.found], [("treg", ()), ("lookupuser", ())])
        self.found.sync(self.runtime.database, self.layer)
        self.door = PaidLookups(self.found)
        self.treg.install(NS(registry=self.runtime.application.registry, database=self.runtime.database,
                             extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id),
                             paid_lookups=self.door))
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        self.ops = register(self.runtime.application.registry, self.found,
                            runtime=NS(application=self.runtime.application, extension_setups=self.setups))
        self.folder = PrivateFolder(self.paths.instance_root, "treg")
        # Every log line the calls of this test write.
        self.lines = []
        test = self

        class Lines(logging.Handler):
            def emit(self, record):
                test.lines.append(self.format(record))
        root, handler = logging.getLogger(), Lines(logging.DEBUG)
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        self.agent = NS(agent_id="agent-1")

    def setup_call(self, args, key=None):
        return self.runtime.application.invoke(self.runtime.coordinator, "extensions_setup",
                                               {"scope": "global", "extension": "treg", **args},
                                               InvocationOptions(idempotency_key=key or new_id()))

    def ok(self, args, **options):
        result = self.setup_call(args, **options)
        self.assertEqual(result.status, "ok", plain(result.error))
        return plain(result.data)

    def holding(self, value):
        """Every place outside treg's private folder that holds ``value``: a row of any table of the store, a file under
        the temporary folder (the store's files included, so the plan and the receipt too), or a log line."""
        found = []
        with self.runtime.database.read() as uow:
            tables = [row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                for row in uow.connection.execute(f'SELECT * FROM "{table}"'):
                    if any(value.encode() in item if isinstance(item, bytes) else value in str(item) for item in row):
                        found.append("table " + table)
        found += ["file " + str(path.relative_to(self.root)) for path in self.root.rglob("*")
                  if path.is_file() and not path.is_symlink() and path != self.folder.path / "setup.json"
                  and value.encode() in path.read_bytes()]
        found += ["log " + line for line in self.lines if value in line]
        return found

    def test_the_hand_in_sets_treg_up_and_the_door_then_answers_ready(self):
        guide = (TREG_FOLDER / "plugin" / "instructions" / "setup.md").read_text().strip()
        status = self.ok({"action": "status"})
        self.assertEqual((status["extension"]["status"], status["guide"]), ("not_set_up", guide))
        self.assertEqual(status["fields"], [{"id": "key", "label": "treg key", "secret": True}])
        self.assertEqual(self.found.get("treg").status, "not_set_up")
        given = self.ok({"action": "give", "values": {"key": KEY}}, key=new_id())
        self.assertEqual((given["extension"]["status"], given["extension"]["note"]), ("ready", None))
        self.assertEqual(self.found.get("treg").status, "ready")
        self.assertEqual(json.loads((self.folder.path / "setup.json").read_text()), {"key": KEY})
        self.assertNotIn(KEY, json.dumps(given))
        self.assertEqual(self.holding(KEY), [])
        # The account check treg made for the hand-in is the only request it sent, and it carried the key.
        self.assertEqual([request.path for request in self.requests], ["/auth/me"])
        state = self.door.state(self.agent, extension="lookupuser")
        self.assertEqual(state, {"provider": "treg", "ready": True, "reason": None, "balance_usd": 4.2,
                                 "ceiling_usd": 1.0})
        self.assertEqual([request.path for request in self.requests], ["/auth/me", "/auth/me", "/orgs/7/balance"])


if __name__ == "__main__":
    unittest.main()