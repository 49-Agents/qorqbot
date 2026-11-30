"""The treg extension under the extension contract: the tools and what they check, the key set-up that keeps the owner's
key in the private folder, the lookup ceiling in ``settings.json``, and a dormant factory and install."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut.extension_lookups import PaidLookups
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import KeySetup
from qorqut.extensions import ExtensionSet
from qorqut_system import private_files

# The extension is bundled source beside the host (qorqut-code/extensions/treg/code).
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "treg" / "code"))

from qorqut_treg import config as settings, operations
from qorqut_treg.client import Answer, CALL_LIMIT, TregClient, query_string
from qorqut_treg.extension import REFUSED, Treg, create

# A made-up value in the shape of a key. It is assembled from words so a secret scanner does not read it as a real one.
KEY = "-".join(("made", "up", "treg", "key", "for", "tests"))
DATA = {"id": "serpstat.google.keywords.volume", "kind": "data", "method": "POST", "scope": "any_account",
        "name": "Keyword volume", "summary": "Search volume for keywords", "provider": "serpstat",
        "cost": {"usd": 0.0005, "type": "per_result", "unit": "keyword", "note": "n" * 900, "source": "docs"},
        "input": {"bodyType": "json", "body": {"keywords": {"type": "array"}}}}
ACTION = {"id": "x.tweet.create", "kind": "action", "method": "POST", "name": "Post a tweet", "cost": {"usd": 0.01}}
READ_GET = {"id": "scrape.x.profile", "kind": "data", "method": "GET", "name": "Profile", "cost": {"usd": 0.002}}
DELETE = {"id": "odd.data.remove", "kind": "data", "method": "DELETE", "name": "Odd"}
# The example request is a list of one item, as DataForSEO tools have it in treg's catalogue.
POST_LIST = {"id": "dataforseo.google.domain.ranked_keywords", "kind": "data", "method": "POST",
             "name": "Ranked keywords", "cost": {"usd": 0.001},
             "test_request": {"body": [{"target": "moz.com", "location_code": 2840, "language_code": "en", "limit": 2}]}}
POST_OBJECT = {"id": "moz.backlinks.list", "kind": "data", "method": "POST", "name": "Backlinks",
               "cost": {"usd": 0.002}, "test_request": {"body": {"target": "moz.com"}}}
TOOLS = {entry["id"]: entry for entry in (DATA, ACTION, READ_GET, DELETE, POST_LIST, POST_OBJECT)}


class FakeClient:
    def __init__(self):
        self.calls, self.tool_reads, self.accounts = [], [], []
        self.answer = Answer(200, {"x-treg-cost-micro": "500", "x-treg-call-id": "call-1", "x-treg-served-by": "serpstat"}, {"rows": [1, 2]})
        self.refuse_key = False
        self.balance_failure = None

    def search(self, query, limit):
        return {"total": 40, "results": [DATA, ACTION, "junk"], "hints": ["treg call something"]}

    def tool(self, tool_id):
        self.tool_reads.append(tool_id)
        entry = TOOLS.get(tool_id)
        return None if entry is None else {"endpoint": entry, "example_response": {"rows": ["x" * 9000]}, "hints": ["run it"]}

    def call(self, tool_id, method, params, *, key, ceiling_usd):
        self.calls.append(NS(tool_id=tool_id, method=method, params=params, key=key, ceiling=ceiling_usd))
        return self.answer

    def account(self, key):
        self.accounts.append(key)
        if self.refuse_key:
            raise DomainError("invalid_key", "treg did not accept this key")
        return {"org_id": 7, "org": "team"}

    def balance(self, key):
        self.account(key)
        if self.balance_failure is not None:
            raise self.balance_failure
        return {"balance_usd": 4.2}


class Registry:
    def __init__(self):
        self.descriptors = {}

    def register(self, descriptor):
        self.descriptors[descriptor.name] = descriptor


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        private_files.make_private_directory(self.root / "config", parents=True)
        private_files.make_private_directory(self.root)
        self.client = FakeClient()
        self.extension = Treg(client=self.client)
        self.registry = Registry()
        self.profile = NS(data={"role": {"id": "global-worker"}, "status": "active"}, scope=NS(kind="ecosystem"))
        resolver = NS(profile=lambda principal, connection=None: (self.profile, None))
        # The paid-lookup door is core's; treg offers it its provider at install, and these tests never buy through it.
        self.door = PaidLookups(NS())
        self.runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, resolver=resolver, database=None,
                          extension_private=lambda ext_id: PrivateFolder(self.root, ext_id), paid_lookups=self.door)
        self.extension.install(self.runtime)
        self.ops = self.extension.operations
        self.folder = self.extension.folder
        self.agent = NS(principal_kind="agent", principal_id="agent-1", principal=object(), project_id=None)

    def save_key(self, key=KEY):
        """The set-up's saved value, as ``KeySetup.accept`` writes it."""
        self.folder.write("setup.json", json.dumps({"key": key}, sort_keys=True).encode())

    def invoke(self, name, args, *, worker=True, coordinator=None, context=None):
        with mock.patch("qorqut.agents.worker_access.is_worker", return_value=worker), \
                mock.patch("qorqut.management.ManagementService._coordinator", return_value=coordinator):
            return self.registry.descriptors[name].read(context or self.agent, args, None, NS(connection=None))

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(DomainError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class DeclarationTest(Base):
    def test_the_extension_gives_the_contract_parts_and_its_four_global_reads(self):
        ExtensionSet((create(),))
        self.assertEqual(set(self.registry.descriptors), set(operations.NAMES))
        for descriptor in self.registry.descriptors.values():
            self.assertEqual((descriptor.effect_kind, descriptor.default_mode, descriptor.external_read, descriptor.supports_signoff),
                             ("read", "allow", True, False))
            self.assertEqual(set(descriptor.exposure), {"mcp"})
            self.assertEqual(set(descriptor.scope_kinds), {"global"})
        # Only the parts a contract extension may give: its catalog, its install and its key set-up. No route, policy
        # rule, error status, storage contribution or private signing rule.
        self.assertIsInstance(self.extension.setup_handler(), KeySetup)
        self.assertEqual([(item.owner, set(item.tables)) for item in self.extension.tables()],
                         [("treg", {operations.CALLS_TABLE})])
        self.assertEqual((self.extension.owner_routes(), self.extension.integration_routes(),
                          self.extension.agent_routes()), ((), (), ()))
        self.assertEqual((self.extension.error_statuses(), self.extension.policy_rules()), ({}, {}))
        self.assertIsNone(self.extension.assets())

    def test_the_factory_takes_no_configuration(self):
        self.assertEqual(create().id, "treg")
        create({})                                  # an empty entry changes nothing
        refused = self.refused("invalid_installation", create, {"lookup_ceiling_usd": 0.5})
        self.assertIn("takes no configuration", refused.message)

    def test_the_four_tools_keep_their_names(self):
        self.assertEqual(operations.NAMES, ("treg_search", "treg_tool_get", "treg_lookup", "treg_balance"))


class DormancyTest(Base):
    def test_the_factory_and_install_read_no_key_and_no_settings_file_start_nothing_and_contact_nothing(self):
        # Damaged files in the private folder: a factory or an install that read one would refuse here.
        self.folder.write("setup.json", b"not a set-up")
        self.folder.write("settings.json", b"not settings")
        extension = Treg(client=self.client)
        self.runtime.paid_lookups = PaidLookups(NS())        # a start builds a new runtime, and so a new door
        extension.install(self.runtime)
        self.assertEqual((self.client.accounts, self.client.calls, self.client.tool_reads), ([], [], []))
        # The ceiling is read at a call, not at start: the damaged file refuses the call with one fixed sentence.
        self.save_key()
        refused = self.refused("invalid_configuration", extension.operations.lookup, {"tool_id": DATA["id"]})
        self.assertEqual(refused.message, settings.INVALID)
        self.assertEqual(self.client.calls, [])

    def test_an_install_creates_no_private_folder(self):
        self.assertFalse(self.folder.path.exists())
        self.assertEqual(self.extension.setup_handler().status().state, "not_set_up")
        self.assertFalse(self.folder.path.exists())


class AccessTest(Base):
    def test_a_general_worker_and_the_configured_ordubashy_may_call(self):
        self.assertEqual(self.invoke(operations.SEARCH, {"query": "keywords"})["total"], 40)
        self.profile.data["role"]["id"] = "ordubashy"
        self.assertEqual(self.invoke(operations.SEARCH, {"query": "keywords"}, worker=False, coordinator="agent-1")["total"], 40)

    def test_everyone_else_is_refused(self):
        self.profile.data["role"]["id"] = "ordubashy"
        self.refused("forbidden", self.invoke, operations.SEARCH, {"query": "k"}, worker=False, coordinator="another-agent")
        self.profile.data["role"]["id"] = "learning-applier"
        self.refused("forbidden", self.invoke, operations.SEARCH, {"query": "k"}, worker=False)
        self.profile.data.update(role={"id": "global-worker"}, status="archived")
        self.refused("forbidden", self.invoke, operations.SEARCH, {"query": "k"})
        owner = NS(principal_kind="human", principal_id="owner", principal=object(), project_id=None)
        self.refused("forbidden", self.invoke, operations.SEARCH, {"query": "k"}, context=owner)
        project = NS(principal_kind="agent", principal_id="agent-1", principal=object(), project_id="b")
        self.refused("forbidden", self.invoke, operations.SEARCH, {"query": "k"}, context=project)


class CatalogTest(Base):
    def test_search_returns_a_short_row_per_tool_and_none_of_tregs_own_instructions(self):
        found = self.invoke(operations.SEARCH, {"query": "keywords"})
        self.assertEqual([row["tool_id"] for row in found["results"]], [DATA["id"], ACTION["id"]])
        first, second = found["results"]
        self.assertTrue(first["runs_with_treg_lookup"])
        self.assertFalse(second["runs_with_treg_lookup"])
        self.assertEqual(first["cost"], {"usd": 0.0005, "type": "per_result", "unit": "keyword", "note": "n" * 300})
        self.assertNotIn("hints", found)
        self.assertNotIn("input", first)

    def test_a_tool_is_read_with_its_inputs_price_and_ceiling(self):
        tool = self.invoke(operations.TOOL_GET, {"tool_id": DATA["id"]})
        self.assertEqual((tool["method"], tool["lookup_ceiling_usd"], tool["runs_with_treg_lookup"]),
                         ("POST", 1.0, True))
        self.assertEqual(tool["input"], DATA["input"])
        self.assertEqual(len(tool["example_answer"]), operations.MAX_EXAMPLE_CHARACTERS)
        self.assertNotIn("hints", tool)
        action = self.invoke(operations.TOOL_GET, {"tool_id": ACTION["id"]})
        self.assertFalse(action["runs_with_treg_lookup"])
        self.assertIn("action", action["why_not"])

    def test_a_tools_price_ceiling_is_read_from_the_private_settings_file(self):
        self.folder.write("settings.json", b'{"lookup_ceiling_usd": 0.25}')
        self.assertEqual(self.invoke(operations.TOOL_GET, {"tool_id": DATA["id"]})["lookup_ceiling_usd"], 0.25)

    def test_an_unknown_tool_is_not_found_and_a_known_one_is_read_from_treg_once(self):
        self.refused("not_found", self.invoke, operations.TOOL_GET, {"tool_id": "no.such.tool"})
        self.invoke(operations.TOOL_GET, {"tool_id": DATA["id"]})
        self.invoke(operations.TOOL_GET, {"tool_id": DATA["id"]})
        self.assertEqual(self.client.tool_reads.count(DATA["id"]), 1)


class CeilingTest(Base):
    def test_a_missing_file_means_the_default(self):
        self.assertEqual(self.ops.ceiling(), 1.0)

    def test_the_file_sets_the_ceiling(self):
        for saved, expected in ((b'{"lookup_ceiling_usd": 0.25}', 0.25), (b'{"lookup_ceiling_usd": 1}', 1.0),
                                (b"{}", 1.0)):
            self.folder.write("settings.json", saved)
            self.assertEqual(self.ops.ceiling(), expected)

    def test_a_file_that_cannot_be_read_or_holds_another_value_is_refused_with_one_fixed_sentence(self):
        for saved in (b"not json", b'{"lookup_ceiling_usd": 0}', b'{"lookup_ceiling_usd": 5}',
                      b'{"lookup_ceiling_usd": true}', b'{"lookup_ceiling_usd": "0.2"}', b'{"other": 0.2}', b"[]"):
            self.folder.write("settings.json", saved)
            refused = self.refused("invalid_configuration", self.ops.ceiling)
            self.assertEqual(refused.message, settings.INVALID)

    @unittest.skipIf(sys.platform == "win32",
                     "Windows has no chmod: a file's access rules are not widened by its mode; the layer's own Windows "
                     "tests hold a file others may read")
    def test_a_settings_file_other_users_can_read_is_refused(self):
        self.folder.write("settings.json", b'{"lookup_ceiling_usd": 0.25}')
        os.chmod(self.folder.path / "settings.json", 0o644)
        self.refused("invalid_configuration", self.ops.ceiling)

    def test_an_agent_can_only_lower_the_ceiling_for_one_call(self):
        self.save_key()
        self.folder.write("settings.json", b'{"lookup_ceiling_usd": 0.25}')
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"], "max_cost_usd": 0.05})
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"], "max_cost_usd": 0.9})
        self.assertEqual([call.ceiling for call in self.client.calls], [0.05, 0.25])

    def test_the_default_is_a_dollar_and_only_a_saved_file_or_one_call_can_lower_it(self):
        self.save_key()
        self.assertEqual(self.ops.ceiling(), 1.0)
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"], "max_cost_usd": 0.25})
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"]})
        self.assertEqual([call.ceiling for call in self.client.calls], [0.25, 1.0])
        self.folder.write("settings.json", b'{"lookup_ceiling_usd": 0.25}')
        self.assertEqual(self.ops.ceiling(), 0.25)
        self.folder.write("settings.json", b'{"lookup_ceiling_usd": 1.01}')
        refused = self.refused("invalid_configuration", self.ops.ceiling)
        self.assertEqual(refused.message, settings.INVALID)


class RequestBodyTest(unittest.TestCase):
    """Requirement A's one rule alone: the inputs one lookup sends, in the shape the tool takes."""

    def test_the_body_is_the_shape_the_tool_takes(self):
        cases = (
            ("GET with an object", READ_GET, {"q": "x"}, {"q": "x"}),
            ("GET with a list is refused", READ_GET, [{"q": "x"}], operations.GET_TAKES_AN_OBJECT),
            ("POST whose example is a list, with an object", POST_LIST, {"target": "moz.com"}, [{"target": "moz.com"}]),
            ("POST whose example is a list, with a list", POST_LIST, [{"target": "moz.com"}], [{"target": "moz.com"}]),
            ("POST whose example is a list, with absent params", POST_LIST, None, [{}]),
            ("POST whose example is an object", POST_OBJECT, {"target": "moz.com"}, {"target": "moz.com"}),
            ("POST with no test_request", DATA, {"keywords": ["seo"]}, {"keywords": ["seo"]}),
        )
        for label, entry, params, expected in cases:
            with self.subTest(label):
                if isinstance(expected, str):
                    with self.assertRaises(DomainError) as caught:
                        operations._request_body(entry, params)
                    self.assertEqual((caught.exception.code, caught.exception.message),
                                     ("validation_error", expected))
                else:
                    self.assertEqual(operations._request_body(entry, params), expected)


class RefusalTest(unittest.TestCase):
    """Requirement A's one rule alone: which answers are a refusal, and of which kind."""

    REFUSED = {"x-treg-error": "1"}

    def test_a_queued_task_that_is_not_this_keys_is_an_ordinary_refusal_not_a_bad_key(self):
        cases = (
            ("403 with the word in detail",
             Answer(403, self.REFUSED, {"detail": {"error": "async_resource_not_owned"}}), "other"),
            ("403 with the word at the top", Answer(403, self.REFUSED, {"error": "async_resource_not_owned"}), "other"),
            ("401 with the word", Answer(401, self.REFUSED, {"error": "async_resource_not_owned"}), "other"),
            ("403 with invalid_key", Answer(403, self.REFUSED, {"error": "invalid_key"}), "bad_key"),
            ("403 with no word", Answer(403, self.REFUSED, {"detail": {"message": "no"}}), "bad_key"),
            ("403 without funds", Answer(403, self.REFUSED, {"error": "funds_required"}), "other"),
            ("403 with a blocked tag", Answer(403, self.REFUSED, {"error": "tag_blocked"}), "other"),
            ("402 over the ceiling", Answer(402, self.REFUSED, {"error": "route_max_cost"}), "over_ceiling"),
            ("402 without funds", Answer(402, self.REFUSED, {"error": "funds_required"}), "no_funds"),
            ("the same body without the header",
             Answer(403, {}, {"detail": {"error": "async_resource_not_owned"}}), None),
        )
        for label, answer, expected in cases:
            with self.subTest(label):
                self.assertEqual(operations.refusal(answer), expected)


class LookupTest(Base):
    def setUp(self):
        super().setUp()
        self.save_key()

    def test_a_lookup_runs_with_the_owners_key_the_catalogs_method_and_the_service_ceiling(self):
        result = self.invoke(operations.LOOKUP, {"tool_id": DATA["id"], "params": {"keywords": ["seo"]}})
        call = self.client.calls[0]
        self.assertEqual((call.tool_id, call.method, call.params, call.key, call.ceiling),
                         (DATA["id"], "POST", {"keywords": ["seo"]}, KEY, 1.0))
        self.assertEqual(result, {"tool_id": DATA["id"], "ok": True, "status": 200, "cost_usd": 0.0005, "call_id": "call-1",
                                  "served_by": "serpstat", "result": {"rows": [1, 2]}})

    def test_an_agent_can_lower_the_ceiling_for_one_call(self):
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"], "max_cost_usd": 0.01})
        self.invoke(operations.LOOKUP, {"tool_id": READ_GET["id"], "max_cost_usd": 0.9})
        self.assertEqual([call.ceiling for call in self.client.calls], [0.01, 0.9])
        self.assertEqual(self.client.calls[0].method, "GET")

    def test_a_lookup_sends_the_inputs_in_the_shape_the_tools_example_request_shows(self):
        self.invoke(operations.LOOKUP, {"tool_id": POST_LIST["id"], "params": {"target": "moz.com"}})
        self.invoke(operations.LOOKUP, {"tool_id": POST_OBJECT["id"], "params": {"target": "moz.com"}})
        self.assertEqual([call.params for call in self.client.calls],
                         [[{"target": "moz.com"}], {"target": "moz.com"}])

    def test_a_get_tool_given_a_list_is_refused_and_nothing_is_sent(self):
        error = self.refused("validation_error", self.invoke, operations.LOOKUP,
                             {"tool_id": READ_GET["id"], "params": [{"q": "x"}]})
        self.assertEqual(error.message, operations.GET_TAKES_AN_OBJECT)
        self.assertEqual(self.client.calls, [])

    def test_an_action_or_an_unusual_method_never_reaches_treg(self):
        for tool_id in (ACTION["id"], DELETE["id"]):
            self.refused("forbidden", self.invoke, operations.LOOKUP, {"tool_id": tool_id})
        self.refused("not_found", self.invoke, operations.LOOKUP, {"tool_id": "no.such.tool"})
        self.assertEqual(self.client.calls, [])

    def test_without_a_key_nothing_is_called_and_the_agent_is_told_where_it_is_set_up(self):
        self.folder.remove("setup.json")
        error = self.refused("operation_unavailable", self.invoke, operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertEqual(error.message, operations.NOT_SET_UP)
        self.assertIn("treg card in Settings, Connections", error.message)
        self.assertIn("extensions_setup", error.message)
        self.assertEqual(self.client.calls, [])

    def test_tregs_refusals_are_explained(self):
        refused = {"x-treg-error": "1"}
        self.client.answer = Answer(402, refused, {"error": "route_max_cost", "estimated_cost_micro": 900000})
        result = self.invoke(operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertFalse(result["ok"])
        self.assertIn("$1.00 ceiling", result["note"])
        self.client.answer = Answer(402, refused, {"detail": {"error": "insufficient_balance"}})
        self.assertIn("balance is too low", self.invoke(operations.LOOKUP, {"tool_id": DATA["id"]})["note"])
        self.client.answer = Answer(401, refused, {"error": "invalid_token"})
        error = self.refused("operation_unavailable", self.invoke, operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertEqual(error.message, operations.BAD_KEY)
        self.assertIn("treg card in Settings, Connections", error.message)
        # The provider's own 401, relayed by treg, is an answer and not a key problem.
        self.client.answer = Answer(401, {}, {"message": "profile is private"})
        self.assertEqual(self.invoke(operations.LOOKUP, {"tool_id": DATA["id"]})["status"], 401)

    def test_a_queued_task_the_saved_key_did_not_post_is_answered_with_its_own_note_and_the_body(self):
        body = {"detail": {"error": "async_resource_not_owned",
                           "message": "this async task or result is not available to the current team"}}
        self.client.answer = Answer(403, {"x-treg-error": "1"}, body)
        result = self.invoke(operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertEqual(result["status"], 403)
        self.assertEqual(result["note"],
                         "treg refused: this task or result is not one the saved key may read. A queued task is read "
                         "with the key that posted it; check the id.")
        self.assertEqual(result["result"], body)

    def test_a_refused_key_is_still_raised_as_bad_key(self):
        self.client.answer = Answer(403, {"x-treg-error": "1"}, {"error": "invalid_key"})
        error = self.refused("operation_unavailable", self.invoke, operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertEqual(error.message, operations.BAD_KEY)

    def test_a_very_large_answer_is_cut_to_its_start(self):
        self.client.answer = Answer(200, {"x-treg-cost-micro": "1000"}, {"rows": ["y" * 1000] * 400})
        result = self.invoke(operations.LOOKUP, {"tool_id": DATA["id"]})
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["result_preview"]), operations.PREVIEW_CHARACTERS)
        self.assertNotIn("result", result)
        self.assertEqual(result["cost_usd"], 0.001)

    def test_a_saved_key_treg_no_longer_accepts_is_reported_without_the_key(self):
        self.client.refuse_key = True
        error = self.refused("operation_unavailable", self.invoke, operations.BALANCE, {})
        self.assertEqual(error.message, operations.BAD_KEY)
        self.assertNotIn(KEY, error.message)

    def test_the_balance_is_read_with_the_key(self):
        self.assertEqual(self.invoke(operations.BALANCE, {}), {"balance_usd": 4.2})


class StateTest(Base):
    """What treg tells the paid-lookup door, without buying a lookup, calling ``/call/`` or recording one."""

    def state(self):
        return self.ops.state(self.agent)

    def test_without_a_saved_key_it_is_not_set_up(self):
        self.assertEqual(self.state(), {"ready": False, "reason": operations.NOT_SET_UP, "balance_usd": None,
                                        "ceiling_usd": None})
        self.assertEqual((self.client.accounts, self.client.calls), ([], []))

    def test_a_ceiling_that_cannot_be_read_is_reported_and_the_balance_is_not_asked(self):
        self.save_key()
        self.folder.write("settings.json", b"not settings")
        self.assertEqual(self.state(), {"ready": False, "reason": settings.INVALID, "balance_usd": None,
                                        "ceiling_usd": None})
        self.assertEqual((self.client.accounts, self.client.calls), ([], []))

    def test_a_key_treg_refuses_is_bad_key_with_the_ceiling(self):
        self.save_key()
        self.client.refuse_key = True
        self.assertEqual(self.state(), {"ready": False, "reason": operations.BAD_KEY, "balance_usd": None,
                                        "ceiling_usd": 1.0})
        self.assertEqual(self.client.calls, [])

    def test_a_balance_that_cannot_be_read_is_ready_with_the_error_and_the_ceiling(self):
        self.save_key()
        for message in ("treg could not be reached. Try again in a moment.",
                        "treg did not report the balance. Try again in a moment."):
            with self.subTest(message=message):
                self.client.balance_failure = DomainError("operation_unavailable", message)
                self.assertEqual(self.state(), {"ready": True, "reason": message, "balance_usd": None,
                                                "ceiling_usd": 1.0})
                self.assertEqual(self.client.calls, [])

    def test_a_readable_balance_answers_it_and_the_ceiling(self):
        self.save_key()
        self.assertEqual(self.state(), {"ready": True, "reason": None, "balance_usd": 4.2, "ceiling_usd": 1.0})
        self.assertEqual((self.client.accounts, self.client.calls), ([KEY], []))


class KeyTest(Base):
    def files(self, value):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")
                      if path.is_file() and value.encode() in path.read_bytes())

    def test_a_key_is_checked_with_treg_then_kept_in_the_private_folder_and_never_returned(self):
        setup = self.extension.setup_handler()
        self.assertEqual(setup.status().state, "not_set_up")
        self.assertEqual(setup.accept({"key": f"  {KEY}\n"}).state, "ready")
        self.assertEqual(self.client.accounts, [KEY])
        path = self.folder.path / "setup.json"
        self.assertEqual(json.loads(path.read_bytes()), {"key": f"  {KEY}\n"})      # what the owner typed
        if os.name == "nt":
            # Windows keeps no modes: 0600 is the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)))
        else:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.ops.key(), KEY)                                       # stripped for the call
        self.assertEqual(self.files(KEY), ["private/extensions/treg/setup.json"])
        if os.name == "nt":
            # Windows keeps no modes: 0700 is the protected access list that names this user alone.
            self.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(self.folder.path)))
        else:
            self.assertEqual(os.stat(self.folder.path).st_mode & 0o777, 0o700)
        setup.accept({"key": KEY + "2"})            # replaced, not appended
        self.assertEqual(setup.values(), {"key": KEY + "2"})
        self.assertEqual(setup.disconnect().state, "not_set_up")
        self.assertFalse(path.exists())
        self.assertEqual(self.files(KEY), [])

    def test_a_key_treg_refuses_or_a_malformed_one_is_not_saved_and_names_no_part_of_it(self):
        setup = self.extension.setup_handler()
        self.client.refuse_key = True
        refused = setup.accept({"key": KEY})
        self.assertEqual((refused.state, refused.note), ("needs_attention", REFUSED))
        self.assertNotIn(KEY, refused.note)
        self.client.refuse_key = False
        self.client.accounts.clear()
        for wrong in ("short", "has a space in the middle of it"):
            refused = setup.accept({"key": wrong})
            self.assertEqual((refused.state, refused.note), ("needs_attention", REFUSED))
        self.assertEqual(self.client.accounts, [])          # a malformed value never reaches treg
        self.assertEqual(setup.status().state, "not_set_up")
        self.assertEqual(self.files(KEY), [])

    def test_a_treg_that_cannot_be_reached_keeps_its_own_sentence(self):
        setup = self.extension.setup_handler()

        def unreachable(key):
            raise DomainError("operation_unavailable", "treg could not be reached. Try again in a moment.")
        self.extension.client.account = unreachable
        refused = setup.accept({"key": KEY})
        self.assertEqual((refused.state, refused.note),
                         ("needs_attention", "treg could not be reached. Try again in a moment."))


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.answers = []

        def send(method, path, **options):
            self.sent.append(NS(method=method, path=path, **options))
            return self.answers.pop(0)
        self.client = TregClient(send)

    def test_a_get_lookup_sends_a_query_string_and_a_post_lookup_a_json_body_both_with_key_and_ceiling(self):
        self.answers = [Answer(200, {}, {}), Answer(200, {}, {})]
        self.client.call("a.b", "GET", {"q": "x y", "tags": ["a", "b"], "deep": True, "none": None}, key=KEY, ceiling_usd=0.1)
        self.client.call("a.b", "POST", {"q": "x"}, key=KEY, ceiling_usd=0.05)
        get, post = self.sent
        self.assertEqual((get.path, get.query), ("/call/a.b", "q=x+y&tags=a&tags=b&deep=true"))
        self.assertEqual(get.headers, {"X-Treg-Token": KEY, "X-Treg-Route-Max-Cost": "0.1"})
        self.assertEqual((post.body, post.headers["X-Treg-Route-Max-Cost"]), ({"q": "x"}, "0.05"))

    def test_an_empty_list_body_is_sent_as_a_list(self):
        self.answers = [Answer(200, {}, {})]
        self.client.call("a.b", "POST", [], key=KEY, ceiling_usd=0.1)
        self.assertEqual(self.sent[0].body, [])

    def test_a_call_reads_up_to_sixteen_mebibytes_for_a_get_and_a_post(self):
        self.assertEqual(CALL_LIMIT, 16 * 1024 * 1024)
        self.answers = [Answer(200, {}, {}), Answer(200, {}, {})]
        self.client.call("a.b", "GET", {"q": "x"}, key=KEY, ceiling_usd=0.1)
        self.client.call("a.b", "POST", {"q": "x"}, key=KEY, ceiling_usd=0.1)
        self.assertEqual([request.limit for request in self.sent], [CALL_LIMIT, CALL_LIMIT])

    def test_the_catalog_is_read_without_the_key(self):
        self.answers = [Answer(200, {}, {"endpoint": {"id": "a.b", "kind": "data"}}), Answer(404, {}, {"detail": {}}),
                        Answer(200, {}, {"endpoint": {"id": "other.tool", "kind": "data"}})]
        self.assertEqual(self.client.tool("a.b")["endpoint"]["kind"], "data")
        self.assertIsNone(self.client.tool("no.such"))
        with self.assertRaises(DomainError):
            self.client.tool("a.b")                 # an answer about a different tool is not trusted
        self.assertTrue(all(getattr(request, "headers", None) is None for request in self.sent))

    def test_the_account_is_the_keys_team_or_the_one_active_team_of_a_personal_key(self):
        self.answers = [Answer(200, {}, {"org_id": 3, "org": "acme"})]
        self.assertEqual(self.client.account(KEY), {"org_id": 3, "org": "acme"})
        self.answers = [Answer(200, {}, {"email": "x"}), Answer(200, {}, [{"org_id": 1, "slug": "a"}, {"org_id": 2, "slug": "b", "active": True}])]
        self.assertEqual(self.client.account(KEY), {"org_id": 2, "org": "b"})
        self.answers = [Answer(401, {}, {"detail": "bad"})]
        with self.assertRaises(DomainError) as caught:
            self.client.account(KEY)
        self.assertEqual(caught.exception.code, "invalid_key")
        self.answers = [Answer(200, {}, {}), Answer(200, {}, [{"org_id": 1, "slug": "a"}, {"org_id": 2, "slug": "b"}])]
        with self.assertRaises(DomainError):
            self.client.account(KEY)                # several teams, none active: never guess whose money to spend

    def test_the_balance_is_reported_in_dollars(self):
        self.answers = [Answer(200, {}, {"org_id": 3, "org": "acme"}), Answer(200, {}, {"balance_micro": 4_200_000})]
        self.assertEqual(self.client.balance(KEY), {"balance_usd": 4.2})
        self.assertEqual((self.sent[1].path, self.sent[1].headers["X-Treg-Org"]), ("/orgs/3/balance", "acme"))

    def test_query_strings(self):
        self.assertEqual(query_string({"a": 1, "b": {"c": 2}, "d": False}), "a=1&b=%7B%22c%22%3A2%7D&d=false")
        self.assertEqual(query_string(None), "")


if __name__ == "__main__":
    unittest.main()