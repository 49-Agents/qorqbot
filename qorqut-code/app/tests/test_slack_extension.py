"""The Slack extension's declaration under the extension contract: catalog, policy rules, error statuses, guidance, services,
set-up handler, assets and the inbox source, and what its install registers. Nothing contacts Slack and nothing starts. The
folder as Qorqbot loads it (manifest, checker, registry, switch) is ``test_slack_contract.py``."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import DomainError

FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "slack"
sys.path.insert(0, str(FOLDER / "code"))

from qorqut.composition.assembly import host_assembly, require_additive_registrations  # noqa: E402
from qorqut.composition.catalog import builtin_registry  # noqa: E402
from qorqut.composition.policy import resolve_operation_policy  # noqa: E402
from qorqut.extension_private import PrivateFolder  # noqa: E402
from qorqut.extensions import ExtensionSet  # noqa: E402
from qorqut.service.changes import ChangeFeed  # noqa: E402
from qorqut_operations.background import ProgramRegistry  # noqa: E402

from qorqut_slack import extension as module, reads, setup  # noqa: E402
from qorqut_slack.extension import Slack, create  # noqa: E402
from qorqut_slack.operations import OPERATION, PROGRAM  # noqa: E402

TOOLS = (*reads.NAMES, OPERATION)


class DeclarationTest(unittest.TestCase):
    def setUp(self):
        self.slack = create()
        self.selected = ExtensionSet((self.slack,))

    def test_it_adds_to_core_only(self):
        require_additive_registrations(host_assembly(ChangeFeed()), self.selected, {})

    def test_the_catalog_declares_the_four_tools_and_the_registry_builds(self):
        builtin_registry(self.selected)
        kinds = {entry.name for contribution in self.slack.catalog() for entry in contribution.entries}
        self.assertEqual(kinds, set(TOOLS))
        self.assertTrue(all(name.startswith("slack_") for name in kinds))

    def test_policy_rules_guidance_and_private_signoffs_name_only_its_own_tools(self):
        self.assertEqual(set(self.slack.policy_rules()), set(TOOLS))
        self.assertEqual(set(self.selected.operation_guidance) & set(TOOLS), {OPERATION})
        self.assertEqual(set(self.selected.private_signoffs) & set(TOOLS), {OPERATION})
        self.assertEqual(self.slack.global_discovery_operations(), (OPERATION,))

    def test_the_rate_limit_error_is_slacks_own_code(self):
        self.assertEqual(self.slack.error_statuses(), {"slack_rate_limited": 429})
        self.assertIn("slack_rate_limited", self.selected.error_statuses)
        self.assertNotIn("rate_limited", self.selected.error_statuses)

    def test_the_inbox_source_is_registered_and_not_subscribable(self):
        handler = self.selected.sources.get("slack_messages")
        self.assertIsNotNone(handler)
        self.assertIn("slack_messages", self.selected.sources.sources)
        self.assertNotIn("slack_messages", self.selected.sources.subscribable)
        self.assertIsNone(handler.item_type)

    def test_assets_and_no_owner_routes(self):
        assets = self.selected.assets["slack"]
        self.assertEqual((assets.scripts, assets.styles), (("slack.js",), ("slack.css",)))
        for name in ("slack.js", "slack.css"):
            self.assertIsNotNone(self.selected.asset_file("slack", name), name)
        self.assertFalse((Path(module.__file__).parent / "assets" / ".gitkeep").exists())
        owner, _, _ = self.selected.routes()
        self.assertEqual({key for key in owner if key[1][:3] == ("root", "extensions", "slack")}, set())

    def test_the_guidance_is_short_and_states_what_the_descriptions_do_not(self):
        text = self.selected.operation_guidance[OPERATION](None)
        self.assertIn("third-party evidence", text)
        self.assertIn("Signoff", text)
        self.assertLess(len(text), 900)

    def test_a_non_empty_configuration_is_refused(self):
        self.assertIsInstance(create(), Slack)
        self.assertIsInstance(create({}), Slack)
        for config in ({"token": "x"}, "x", ["a"]):
            with self.assertRaises(DomainError):
                create(config)

    def test_making_the_declaration_reads_nothing_and_starts_nothing(self):
        self.assertEqual(self.slack.services(), ())
        self.assertIsNone(self.slack.setup_handler())
        self.assertIsNone(self.slack.listener)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.slack = create()
        self.selected = ExtensionSet((self.slack,))
        self.registry = builtin_registry(self.selected)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.programs = ProgramRegistry()
        self.root = Path(folder.name).resolve()
        self.runtime = NS(paths=NS(instance_root=self.root), registry=self.registry, programs=self.programs,
                          application=NS(database=None), database=None,
                          extension_private=lambda ext_id: PrivateFolder(self.root, ext_id))

    def test_before_install_it_has_no_service_and_shows_nothing(self):
        self.assertEqual(self.slack.services(), ())
        self.assertFalse(self.slack.visible(NS(principal_kind="agent", delegation_assignment_id=None, principal_id="a"), None))
        self.assertFalse(self.slack.sources()[0].event_visible(None, NS(), {"project_id": None}, None))

    def test_install_registers_the_tools_the_program_the_set_up_and_the_dormant_listener_service(self):
        self.slack.install(self.runtime)
        for name in TOOLS:
            self.assertIsNotNone(self.registry.get(name).prepare or self.registry.get(name).read, name)
        self.assertFalse(self.registry.known("slack_setup"))
        self.assertIsNotNone(self.programs.get(PROGRAM))
        self.assertEqual([program.background_queue for program in self.programs if program.id == PROGRAM], ["slack"])
        self.assertIsInstance(self.slack.setup_handler(), setup.SlackSetup)
        [service] = self.slack.services()
        self.assertEqual((service.name, service.start_before, service.stop_before), ("slack_listener", "background", "background"))
        self.assertIs(service.service, self.slack.listener)
        self.assertFalse(service.running(service.service))
        service.service.start()                   # no connection record: dormant, no thread, nothing contacted
        self.assertFalse(service.running(service.service))
        service.service.stop(1)
        self.assertFalse((self.root / "private").exists())

    def test_who_sees_which_tool(self):
        self.slack.install(self.runtime)
        expected = {reads.CONVERSATIONS: ("allow", "deny"), reads.MESSAGES: ("allow", "deny"),
                    reads.SEARCH: ("allow", "deny"), OPERATION: ("deny", "deny")}     # sending also needs the owner's grant
        for name, (ordubashy, worker) in expected.items():
            self.assertEqual(resolve_operation_policy(name, {}, {}, self.registry, role_id="ordubashy").mode, ordubashy, name)
            self.assertEqual(resolve_operation_policy(name, {}, {}, self.registry, role_id="global-worker").mode, worker, name)
        self.assertEqual(resolve_operation_policy(OPERATION, {}, {OPERATION: "signoff"}, self.registry, role_id="ordubashy", scope="global").mode, "signoff")
        self.assertEqual(resolve_operation_policy(OPERATION, {}, {OPERATION: "signoff"}, self.registry, role_id="global-worker", scope="global").mode, "deny")


if __name__ == "__main__":
    unittest.main()
