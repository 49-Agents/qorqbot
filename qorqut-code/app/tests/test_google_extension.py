"""The ``google`` extension as the host sees it: its hooks and how it composes the Gmail tools, and the two set-up tools on a real
store with the real Signoff path (held for the owner, approved once, the instructions that come back, the typed secret never
stored). Google and the email engine are fakes; nothing contacts any network."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut.composition.catalog import builtin_registry
from qorqut.composition.policy import resolve_operation_policy
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import ExtensionSet
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, new_id, plain
from qorqut_operations.storage.repositories import decode_row

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from private_thread_runtime import Policy, build_runtime  # noqa: E402
from qorqut_google import oauth, setup, store, text  # noqa: E402
from qorqut_google.extension import Google, create  # noqa: E402
from test_google_setup import (ACCESS, ADDRESS, CLIENT_ID, CODE, REFRESH, SECRET, FakeEngine, FakeGoogle, FakeHost, FakeListener,  # noqa: E402
                               HIDDEN, seen_in)


class ExtensionTest(unittest.TestCase):
    def test_a_configuration_is_refused(self):
        self.assertEqual(create().id, "google")
        self.assertIsNone(create(None).connection())
        for bad in ({"x": 1}, "x", []):
            with self.assertRaises(DomainError) as caught:
                create(bad)
            self.assertEqual(caught.exception.code, "invalid_installation")
        self.assertIsNotNone(create({}))

    def test_the_hooks_name_the_two_set_up_tools_and_carry_the_gmail_tools_in_one_contribution(self):
        extension = create()
        self.assertIsNotNone(extension.gmail, "the Gmail tools of lane E are not in this package yet")
        contributions = extension.catalog()
        self.assertEqual([item.owner for item in contributions], ["google"])
        entries = {entry.name: entry for entry in contributions[0].entries}
        self.assertEqual((entries[text.START_TOOL].supports_signoff, entries[text.START_TOOL].effect_kind), (True, "records"))
        self.assertEqual((entries[text.SETUP_TOOL].supports_signoff, entries[text.SETUP_TOOL].effect_kind), (False, "records"))
        self.assertTrue(all(set(entry.exposure) == {"mcp"} for name, entry in entries.items() if name.startswith("google_setup")))
        gmail = [name for name in entries if name.startswith("gmail_")]
        self.assertIn("gmail_send", gmail)
        self.assertEqual(len(entries), len(contributions[0].entries))             # no operation named twice
        rules = extension.policy_rules()
        self.assertIs(rules[text.START_TOOL], setup.start_policy)
        self.assertIs(rules[text.SETUP_TOOL], setup.setup_policy)
        self.assertTrue({"gmail_send", "gmail_reply", "gmail_forward"} <= set(rules))
        self.assertEqual(extension.global_capabilities(), ("manage_gmail",))
        self.assertEqual(extension.global_discovery_operations()[0], text.START_TOOL)
        self.assertTrue(set(extension.global_discovery_operations()) <= set(entries))
        self.assertTrue({"gmail_send"} <= set(extension.private_signoffs()) and {"gmail_send"} <= set(extension.signoff_outcomes()))
        self.assertTrue(set(extension.error_statuses()) and all(code.startswith("gmail_") for code in extension.error_statuses()))

    def test_the_host_accepts_the_selection_and_the_registry_composes(self):
        extension = create()
        selection = ExtensionSet((extension,))
        registry = builtin_registry(selection)
        self.assertEqual(selection.global_capabilities, frozenset({"manage_gmail"}))
        owner_routes = selection.routes()[0]
        self.assertTrue({key[0] for key in owner_routes if key[1] == ("root", "extensions", "google", "setup")} == {"GET", "POST"}, list(owner_routes))
        self.assertIn(text.START_TOOL, registry.extension_global_discovery)
        # both set-up tools are registered on the open registry by install
        extension.install(NS(paths=NS(instance_root=Path(tempfile.gettempdir())), registry=registry, programs=ProgramRegistry(),
                             application=NS(database=None), extension_private=lambda name: PrivateFolder(Path(tempfile.gettempdir()), name),
                             database=None))
        self.assertEqual((registry.get(text.START_TOOL).supports_signoff, registry.get(text.SETUP_TOOL).supports_signoff), (True, False))
        self.assertIn("read_global_context", {registry.get(text.START_TOOL).global_capability})

    def test_without_the_gmail_package_the_extension_offers_set_up_alone(self):
        real = importlib.import_module

        def missing(name, package=None):
            if name == ".gmail":
                raise ModuleNotFoundError("No module named 'qorqut_google.gmail'", name="qorqut_google.gmail")
            return real(name, package)

        with mock.patch("importlib.import_module", missing):
            extension = create()
        self.assertIsNone(extension.gmail)
        self.assertEqual([entry.name for entry in extension.catalog()[0].entries], [text.START_TOOL, text.SETUP_TOOL])
        self.assertEqual(set(extension.policy_rules()), {text.START_TOOL, text.SETUP_TOOL})
        self.assertEqual((extension.global_capabilities(), extension.private_signoffs(), extension.error_statuses()), ((), {}, {}))
        self.assertEqual(extension.global_discovery_operations(), (text.START_TOOL,))

    def test_a_module_that_is_missing_for_another_reason_is_not_hidden(self):
        real = importlib.import_module

        def broken(name, package=None):
            if name == ".gmail":
                raise ModuleNotFoundError("No module named 'something_else'", name="something_else")
            return real(name, package)

        with mock.patch("importlib.import_module", broken), self.assertRaises(ModuleNotFoundError):
            create()

    def test_nothing_is_offered_until_installed_and_connected(self):
        extension = create()
        self.assertEqual((extension.mail_accounts(), extension.connection(), extension.agent_id()), ((), None, None))
        with self.assertRaises(DomainError):
            extension.engine()
        engine = FakeEngine()
        self.assertIs(Google(engine=engine).engine(), engine)

    def test_what_the_gmail_tools_may_ask_of_the_host_follows_the_saved_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = PrivateFolder(Path(directory).resolve(), "google")
            extension = Google(engine=FakeEngine())
            extension.setup = setup.Setup(folder, FakeHost(), engine=extension.engine)
            self.assertEqual((extension.connection(), extension.agent_id(), extension.mail_accounts()), (None, None, ()))
            record = {"email": ADDRESS.lower(), "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
                      "scopes": list(oauth.SCOPES), "agent_id": "agent-1", "connected_at": "2026-11-29T10:00:00Z"}
            store.save(folder, record)
            connection = extension.connection()
            self.assertEqual((connection["account_id"], connection["email"], extension.agent_id()),
                             (store.account_id(ADDRESS), ADDRESS.lower(), "agent-1"))
            self.assertEqual(seen_in(connection), [])
            accounts = extension.mail_accounts()
            self.assertEqual([(item["kind"], item["address"], item["account_id"]) for item in accounts],
                             [("gmail", ADDRESS.lower(), store.account_id(ADDRESS))])
            self.assertEqual(accounts[0]["refresh_token"], REFRESH)             # the engine is handed the key, in memory only

    def test_the_assets_list_only_files_that_exist(self):
        assets = create().assets()
        self.assertIsNotNone(assets)
        self.assertTrue(all((assets.directory / name).is_file() for name in assets.names()))


class HeldPolicy(Policy):
    """The fixture's policy with the extension's real rule for its two tools."""

    def __init__(self, runtime):
        self.runtime = runtime

    def resolve(self, ctx, descriptor, targets, uow):
        if descriptor.name in (text.START_TOOL, text.SETUP_TOOL):
            role = "ordubashy" if ctx.principal_id == self.runtime.coordinator.principal_id else "global-worker"
            mode = resolve_operation_policy(descriptor.name, {}, {}, self.runtime.application.registry, role_id=role, scope="global").mode
            return PolicyDecision(mode, "test", {"global_capability": descriptor.global_capability})
        return super().resolve(ctx, descriptor, targets, uow)

    def context_for(self, principal_id, **kwargs):
        if principal_id == self.runtime.coordinator.principal_id:
            return self.runtime.coordinator
        return super().context_for(principal_id, **kwargs)


class InstalledTest(unittest.TestCase):
    """The two tools on a real store with the real Signoff path."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name).resolve()
        self.rt = build_runtime(self.dir / "store")
        self.addCleanup(self.rt.database.close)
        self.rt.application.policy = HeldPolicy(self.rt)
        extension = create()
        self.rt.application.registry.extension_policy_rules = extension.policy_rules()
        self.folder = PrivateFolder(self.dir / "instance", "google")
        self.google, self.engine, self.host = FakeGoogle(), FakeEngine(), FakeHost()
        FakeListener.made = []
        self.setup = setup.Setup(self.folder, self.host, engine=lambda: self.engine, transport=self.google.transport(), listen=FakeListener)
        setup.StartTool(self.rt.application, self.setup).register(self.rt.application.registry)
        setup.SetupTool(self.rt.application, self.setup).register(self.rt.application.registry)

    def ask(self, operation, arguments=None, ctx=None):
        return self.rt.application.invoke(ctx or self.rt.coordinator, operation, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def signoff(self, identity):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone())

    def tool(self, arguments, ctx=None):
        result = self.ask(text.SETUP_TOOL, arguments, ctx)
        return plain(result.data) if result.status == "ok" else plain(result.error)["code"]

    def held(self):
        result = self.ask(text.START_TOOL)
        self.assertEqual(result.status, "signoff_required", plain(result.error) if result.error else None)
        return self.signoff(result.signoff["id"])

    def approve(self, row):
        binding = dict(proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                       expected_status_revision=row["status_revision"], idempotency_key=new_id())
        result = self.rt.signoffs.review(self.rt.owner, row["id"], decision="approve", **binding)
        self.assertEqual(result.status, "accepted", plain(result.error) if result.error else None)
        self.rt.signoffs.run_one(row["id"])
        done = self.signoff(row["id"])
        self.assertEqual(done["state"], "applied", done["error_json"])
        return done

    def files(self):
        return [path for path in self.dir.rglob("*") if path.is_file() and path.stat().st_size]

    def nothing_hidden_on_disk(self, *values):
        """No store file (database, write-ahead log, receipts) holds one of ``values``, outside the extension's private folder."""
        self.assertTrue(any(path.name.startswith("operations.sqlite") for path in self.files()), "the store is not being read")
        for path in self.files():
            if self.folder.path in path.parents:
                continue
            data = path.read_bytes()
            for value in values:
                self.assertNotIn(value.encode(), data, f"{value[:12]}... found in {path.name}")

    def test_the_approval_is_held_for_the_owner_on_a_card_that_says_what_is_approved(self):
        row = self.held()
        self.assertEqual((row["state"], row["operation_name"]), ("pending", text.START_TOOL))
        card = json.dumps(plain(json.loads(row["preview_json"]) if isinstance(row["preview_json"], str) else row["preview_json"]))
        for sentence in (text.CARD_TITLE, text.CARD_EFFECT, *(value for _, value in text.CARD_FIELDS)):
            self.assertIn(sentence.replace('"', '\\"'), card)
        for needed in ("Google app", "API terms", "Gmail", "Google Calendar", "sign in to Google yourself"):
            self.assertIn(needed, card)
        self.assertEqual(self.setup.status()["state"], "not_set_up")           # nothing is recorded before the owner decides
        self.assertIsNone(store.load_approval(self.folder))

    def test_approving_records_the_approval_and_the_instructions_come_back_with_the_result(self):
        done = self.approve(self.held())
        approval = store.load_approval(self.folder)
        self.assertEqual(approval["agent_id"], self.rt.coordinator.principal_id)
        self.assertEqual(approval["plan"], done["payload_hash"])
        result = json.loads(done["apply_result_json"]) if isinstance(done["apply_result_json"], str) else done["apply_result_json"]
        self.assertEqual((result["data"]["state"], result["data"]["next"]), ("approved", text.INSTRUCTIONS))
        answer = self.tool({"action": "status"})
        self.assertEqual((answer["state"], answer["next"]), ("approved", text.INSTRUCTIONS))

    def test_nobody_else_can_ask_and_a_second_ask_is_refused_before_a_card_is_made(self):
        for ctx in (self.rt.worker, self.rt.owner):
            result = self.ask(text.START_TOOL, ctx=ctx)
            self.assertNotIn(result.status, {"ok", "signoff_required"})
        self.assertEqual(self.tool({"action": "status"}, self.rt.worker), "policy_denied")
        self.approve(self.held())
        result = self.ask(text.START_TOOL)
        self.assertNotEqual(result.status, "signoff_required")
        self.assertEqual(plain(result.error)["message"], text.ALREADY_APPROVED)

    def test_connect_needs_the_approval_and_the_secret_is_stored_nowhere_outside_the_private_folder(self):
        arguments = {"action": "connect", "client_id": CLIENT_ID, "client_secret": SECRET}
        self.assertEqual(self.tool(arguments), "forbidden")                       # not approved yet
        self.approve(self.held())
        answer = self.tool(arguments)
        self.assertEqual(answer["state"], "waiting_for_google")
        self.assertTrue(answer["consent_url"].startswith(oauth.AUTH_URL))
        self.assertEqual(seen_in(answer), [])
        self.nothing_hidden_on_disk(SECRET)
        pending = store.load_pending(self.folder)
        self.assertEqual(pending["client_secret"], SECRET)                       # the one place that holds it
        state = pending["state"]
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        view = self.tool({"action": "status"})
        self.assertEqual((view["state"], view["email"]), ("connected", ADDRESS.lower()))
        self.assertEqual(seen_in(view), [])
        self.nothing_hidden_on_disk(*HIDDEN)
        self.assertEqual(set(self.host.grants), {(self.rt.coordinator.principal_id, setup.GRANTS)})   # status repeats it, harmlessly

    def test_the_tool_refuses_wrong_arguments_without_quoting_them(self):
        for arguments in ({"action": "status", "client_secret": SECRET}, {"action": "connect", "client_id": CLIENT_ID},
                          {"action": "nope", "client_secret": SECRET}, {"client_secret": SECRET}):
            result = self.ask(text.SETUP_TOOL, arguments)
            self.assertNotEqual(result.status, "ok")
            self.assertEqual(seen_in(json.dumps(plain(result.error), default=str)) if result.error else [], [])
        self.nothing_hidden_on_disk(SECRET)

    def test_disconnect_through_the_tool(self):
        self.approve(self.held())
        self.tool({"action": "connect", "client_id": CLIENT_ID, "client_secret": SECRET})
        state = store.load_pending(self.folder)["state"]
        self.setup.handle_return({"state": state, "code": CODE})
        self.assertEqual(self.tool({"action": "disconnect"})["state"], "not_set_up")
        self.assertEqual(self.engine.deleted, [store.account_id(ADDRESS)])
        self.assertEqual(self.tool({"action": "status"})["state"], "not_set_up")
        self.assertEqual(self.ask(text.START_TOOL).status, "signoff_required")     # a new set-up can be asked for


if __name__ == "__main__":
    unittest.main()
