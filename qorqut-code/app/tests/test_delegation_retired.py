"""Durable delegation is retired: the capability grants nothing but a stored profile that holds it still reads, the tools, the
role skill, the dispatcher routes and the host process are gone, adoption takes the capability out of stored profiles, and a role
published before the retirement still loads."""
from importlib.util import find_spec
import inspect
from pathlib import Path
import re
import unittest
from uuid import uuid4

from qorqut import retired_operations
from qorqut.agents import models
from qorqut.agents.models import AgentProfile
from qorqut.bootstrap import binding, client, handoff_worker, preparation
from qorqut.catalog.packages import validate_policy
from qorqut.migration import package_adoption
from qorqut_agentic.behavior import workspace
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError

CAPABILITY = "manage_delegated_assignments"
ROLE = Path(__file__).resolve().parents[3] / "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles/ordubashy/role.yaml"


def profile(capabilities, **extra):
    return {"schema_version": 2, "agent_id": str(uuid4()), "profile_revision": 1, "name": "ordubashy", "display_name": "Ordubashy",
            "status": "active", "runtime": "codex", "role": {"id": "ordubashy", "version": "1.109.0", "digest": "sha256:" + "a" * 64},
            "scope": {"kind": "ecosystem", "global_capabilities": capabilities}, "assignment_brief": "Coordinate.", "plugins": [],
            "tool_policy": {"overrides": {}}, "presentation": {}, "created_at": "2026-01-01T00:00:00Z", **extra}


class CapabilityTest(unittest.TestCase):
    def test_the_capability_is_retired_and_cannot_be_granted(self):
        self.assertIn(CAPABILITY, models.RETIRED_GLOBAL_CAPABILITIES)
        self.assertNotIn(CAPABILITY, models.GLOBAL_CAPABILITIES)
        with self.assertRaises(DomainError):
            AgentProfile.from_dict(profile(["read_global_context", CAPABILITY]), OperationRegistry())

    def test_a_stored_or_inactive_profile_that_holds_it_still_validates(self):
        stored = AgentProfile.from_dict(profile(["read_global_context", CAPABILITY]), OperationRegistry(), stored=True)
        self.assertIn(CAPABILITY, stored.scope.global_capabilities)
        AgentProfile.from_dict(profile([CAPABILITY], status="inactive"), OperationRegistry())

    def test_adoption_takes_the_capability_out_and_leaves_the_rest(self):
        changes, notes = package_adoption.profile_changes(profile(["read_global_context", CAPABILITY, "manage_calendar"]), {})
        self.assertEqual(changes["scope"]["global_capabilities"], ["read_global_context", "manage_calendar"])
        self.assertEqual(changes["scope"]["kind"], "ecosystem")
        self.assertEqual(notes, [f"capability {CAPABILITY} removed"])
        AgentProfile.from_dict({**profile([]), "scope": changes["scope"]}, OperationRegistry())  # the update is a valid strict write
        self.assertEqual(package_adoption.profile_changes(profile(["read_global_context"]), {}), ({}, []))


class ShippedRoleTest(unittest.TestCase):
    def test_the_role_is_above_the_live_version_and_has_no_delegation(self):
        text = ROLE.read_text()
        self.assertGreaterEqual(tuple(map(int, re.search(r"^version: (\d+)\.(\d+)\.(\d+)$", text, re.M).groups())), (1, 114, 0))
        for gone in ("delegated_assignment", "operations-delegation"):
            self.assertNotIn(gone, text)

    def test_a_role_published_before_the_retirement_still_validates_without_the_tools(self):
        policy = {name: "allow" for name in retired_operations._DELEGATION}
        validate_policy(policy, OperationRegistry())
        with self.assertRaises(DomainError):
            validate_policy({"not_a_removed_tool": "allow"}, OperationRegistry())

    def test_the_policy_a_published_role_gives_the_resolver_has_no_removed_tool(self):
        import tempfile
        from qorqut.catalog.packages import load_package
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "role.yaml").write_text(
                "schema_version: 1\nid: ordubashy\nversion: 1.109.0\nscope_kinds:\n- ecosystem\nbrief: BRIEF.md\n"
                "scope_brief: ecosystem-agent\nskills: []\ndefault_tool_policy:\n  delegated_assignments_create: allow\n"
                "  delegated_assignment_get: signoff\n  delegated_assignments_list: deny\n")
            (root / "BRIEF.md").write_text("Brief.")
            package = load_package(root, "role.yaml", "role", OperationRegistry())
        self.assertEqual(dict(package.manifest["default_tool_policy"]), {})

    def test_the_tools_are_listed_as_removed(self):
        self.assertTrue(set(retired_operations._DELEGATION) <= retired_operations.REMOVED)


class RemovedPartsTest(unittest.TestCase):
    def test_the_dispatcher_the_watch_mode_and_the_flag_are_gone(self):
        self.assertFalse((Path(preparation.__file__).parent / "delegated_runtime.py").exists())
        self.assertFalse((Path(preparation.__file__).parent / "supervisor.py").exists())  # the process is gone; its jobs are the service's
        for module in (handoff_worker, binding, preparation, client):
            source = inspect.getsource(module)
            self.assertNotIn("durable_delegation", source)
            self.assertNotIn("delegated_runtime", source)
        self.assertFalse(hasattr(handoff_worker, "run_watch"))
        self.assertFalse(hasattr(handoff_worker, "main"))
        self.assertNotIn("durable_delegation", inspect.signature(workspace.documents).parameters)

    def test_the_assignment_code_is_gone(self):
        root = Path(preparation.__file__).parents[1]
        for name in ("agents/operational_delegation.py", "composition/delegation.py"):
            self.assertFalse((root / name).exists(), name)
        from qorqut_operations.application import engine
        self.assertNotIn("delegation", inspect.signature(engine.Application).parameters)

    def test_no_agent_route_for_delegation_remains(self):
        from qorqut.service import web
        self.assertNotIn("/api/agent/delegation", inspect.getsource(web))

    @unittest.skipUnless(find_spec("qorqut.release_worker.plugin_adoption"), "the packages leave the release worker out")
    def test_plugin_adoption_keeps_its_cli_version_check(self):
        from qorqut.release_worker import plugin_adoption
        self.assertTrue(plugin_adoption.supported_cli_version("codex-cli 0.155.1"))
        self.assertFalse(plugin_adoption.supported_cli_version("codex-cli 0.155"))
        self.assertFalse(plugin_adoption.supported_cli_version(None))


if __name__ == "__main__":
    unittest.main()
