"""The Slack extension composes in a real host selection beside the other bundled extensions: catalog, policy rules, error
statuses, guidance, services, routes, assets and the inbox source. Nothing contacts Slack and nothing starts."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import DomainError

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"
for name in ("slack", "whatsapp", "treg", "openrouter", "telegram", "google-calendar"):
    sys.path.insert(0, str(EXTENSIONS / name))

from qorqut.composition.assembly import host_assembly, require_additive_registrations  # noqa: E402
from qorqut.composition.catalog import builtin_registry  # noqa: E402
from qorqut.composition.policy import resolve_operation_policy  # noqa: E402
from qorqut.extensions import ExtensionSet, select  # noqa: E402
from qorqut.service.changes import ChangeFeed  # noqa: E402
from qorqut_operations.background import ProgramRegistry  # noqa: E402

from qorqut_slack import extension as module, reads, setup  # noqa: E402
from qorqut_slack.extension import Slack, create  # noqa: E402
from qorqut_slack.operations import OPERATION, PROGRAM  # noqa: E402

FACTORIES = ("qorqut_whatsapp.extension:create", "qorqut_treg.extension:create", "qorqut_openrouter.extension:create",
             "qorqut_telegram.extension:create", "qorqut_google_calendar.extension:create", "qorqut_slack.extension:create")
TOOLS = (*reads.NAMES, OPERATION, setup.TOOL)


def selection():
    return select([{"factory": factory, "config": {}} for factory in FACTORIES])


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.selected = selection()
        self.slack = self.selected.instances()["slack"]

    def test_it_is_selected_beside_the_others_and_adds_to_core_only(self):
        self.assertIn("slack", self.selected.ids)
        require_additive_registrations(host_assembly(ChangeFeed()), self.selected, {})

    def test_the_catalog_declares_the_five_tools_and_the_registry_builds(self):
        registry = builtin_registry(self.selected)
        kinds = {entry.name: entry.effect_kind if hasattr(entry, "effect_kind") else None
                 for contribution in self.slack.catalog() for entry in contribution.entries}
        self.assertEqual(set(kinds), set(TOOLS))

    def test_policy_rules_guidance_and_private_signoffs_name_only_its_own_tools(self):
        self.assertEqual(set(self.slack.policy_rules()), set(TOOLS))
        self.assertEqual(set(self.selected.operation_guidance) & set(TOOLS), {OPERATION})
        self.assertEqual(set(self.selected.private_signoffs) & set(TOOLS), {OPERATION})
        self.assertEqual(self.slack.global_discovery_operations(), (OPERATION,))
        self.assertIn("rate_limited", self.selected.error_statuses)

    def test_the_inbox_source_is_registered_and_not_subscribable(self):
        handler = self.selected.sources.get("slack_messages")
        self.assertIsNotNone(handler)
        self.assertIn("slack_messages", self.selected.sources.sources)
        self.assertNotIn("slack_messages", self.selected.sources.subscribable)
        self.assertIsNone(handler.item_type)

    def test_assets_and_owner_routes(self):
        assets = self.selected.assets["slack"]
        self.assertEqual((assets.scripts, assets.styles), (("slack.js",), ("slack.css",)))
        for name in ("slack.js", "slack.css"):
            self.assertIsNotNone(self.selected.asset_file("slack", name), name)
        self.assertFalse((Path(module.__file__).parent / "assets" / ".gitkeep").exists())
        owner, _, _ = self.selected.routes()
        self.assertEqual({key for key in owner if key[1][:3] == ("root", "extensions", "slack")},
                         {("GET", ("root", "extensions", "slack", "setup")), ("POST", ("root", "extensions", "slack", "setup"))})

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


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.slack = create()
        self.selected = ExtensionSet((self.slack,))
        self.registry = builtin_registry(self.selected)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.programs = ProgramRegistry()
        self.runtime = NS(paths=NS(instance_root=Path(folder.name)), registry=self.registry, programs=self.programs,
                          application=NS(database=None), database=None)

    def test_before_install_it_has_no_service_and_shows_nothing(self):
        self.assertEqual(self.slack.services(), ())
        self.assertFalse(self.slack.visible(NS(principal_kind="agent", delegation_assignment_id=None, principal_id="a"), None))
        self.assertFalse(self.slack.sources()[0].event_visible(None, NS(), {"project_id": None}, None))

    def test_install_registers_the_tools_the_program_and_the_dormant_listener_service(self):
        self.slack.install(self.runtime)
        for name in TOOLS:
            self.assertIsNotNone(self.registry.get(name).prepare or self.registry.get(name).read, name)
        self.assertIsNotNone(self.programs.get(PROGRAM))
        self.assertEqual([program.background_queue for program in self.programs if program.id == PROGRAM], ["slack"])
        [service] = self.slack.services()
        self.assertEqual((service.name, service.start_before, service.stop_before), ("slack_listener", "background", "background"))
        self.assertIs(service.service, self.slack.setup)
        self.assertFalse(service.running(service.service))
        service.service.start()                   # no connection record: dormant, no thread, nothing contacted
        self.assertFalse(service.running(service.service))
        service.service.stop(1)

    def test_who_sees_which_tool(self):
        self.slack.install(self.runtime)
        expected = {setup.TOOL: ("allow", "deny"), reads.CONVERSATIONS: ("allow", "deny"), reads.MESSAGES: ("allow", "deny"),
                    reads.SEARCH: ("allow", "deny"), OPERATION: ("deny", "deny")}     # sending also needs the owner's grant
        for name, (ordubashy, worker) in expected.items():
            self.assertEqual(resolve_operation_policy(name, {}, {}, self.registry, role_id="ordubashy").mode, ordubashy, name)
            self.assertEqual(resolve_operation_policy(name, {}, {}, self.registry, role_id="global-worker").mode, worker, name)
        self.assertEqual(resolve_operation_policy(OPERATION, {}, {OPERATION: "signoff"}, self.registry, role_id="ordubashy", scope="global").mode, "signoff")
        self.assertEqual(resolve_operation_policy(OPERATION, {}, {OPERATION: "signoff"}, self.registry, role_id="global-worker", scope="global").mode, "deny")


if __name__ == "__main__":
    unittest.main()
