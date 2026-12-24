"""The owner's standing grant of the note tools to every worker.

Every shipped agent role except the coordinator and the read-only Watcher grants the five note operations in its role
file; a worker's generated Claude settings allow them; and an agent-profile override can no longer deny one or hold it
for signoff once the role grants it (an existing ``allow`` override is the grant itself). Where the registry
does not hold ``notes_register``, these tests register a stand-in with the same authority shape, so the role files and
the projection are judged the same way with and without it.
"""
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

import yaml

import qorqut_agentic
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError

from qorqut.agents.operations import AgentOperations
from qorqut.agents.resolver import effective_tool_policy
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, WATCHER_ROLE
from qorqut.bootstrap.tool_permissions import permissions
from qorqut.catalog.packages import validate_policy
from qorqut.composition.catalog import builtin_registry
from qorqut.composition.policy import WORKER_NOTE_OPERATIONS, WORKER_ROLES, resolve_operation_policy

ROLES = Path(qorqut_agentic.__file__).resolve().parent / "resources/defaults/roles/imported-roles/native/roles"
FIVE = ("notes_get", "notes_list", "notes_create", "notes_update", "notes_register")


def note_tool_registry():
    """The builtin registry with the five note tools callable. Their authority metadata is the host's own; their
    handlers belong to the Documents domain, which a unit test does not compose, so the descriptors here are stand-ins
    with the same authority shape. Where the catalog
    already holds the metadata of ``notes_register``, the stand-in declaration is skipped and only its stub descriptor
    remains."""
    registry = builtin_registry()
    if not registry.known("notes_register"):
        registry.declare(CatalogEntry("notes_register", True, "records"))
    for name, kind, signoff in (("notes_get", "read", False), ("notes_list", "read", False),
                                ("notes_create", "records", True), ("notes_update", "records", True),
                                ("notes_register", "records", True)):
        try:
            registry.get(name)
        except DomainError:
            if kind == "read":
                registry.register(OperationDescriptor(name, {"type": "object"}, effect_kind="read",
                                                      supports_signoff=False, read=lambda *args, **kwargs: {}))
            else:
                registry.register(OperationDescriptor(name, {"type": "object"}, effect_kind="records",
                                                      supports_signoff=signoff,
                                                      prepare=lambda *args, **kwargs: None,
                                                      apply=lambda *args, **kwargs: None))
    return registry


def shipped_defaults(registry, role_id):
    """The role file's policy map, narrowed to the operations this registry composes (the parity-test filter: a name
    contributed by a part the registry does not compose is not judged here)."""
    manifest = yaml.safe_load((ROLES / role_id / "role.yaml").read_text(encoding="utf-8"))
    return {name: mode for name, mode in manifest["default_tool_policy"].items() if registry.known(name)}


def worker_profile(role_id, overrides=None):
    return NS(data={"role": {"id": role_id}, "plugins": [], "tool_policy": {"overrides": overrides or {}}},
              revision=3, scope=NS(global_capabilities={"read_global_context"}))


class ShippedRoleGrants(unittest.TestCase):
    """Every shipped agent role except the coordinator and the Watcher grants the five note tools."""

    @classmethod
    def setUpClass(cls):
        cls.registry = note_tool_registry()

    def test_every_non_coordinator_non_watcher_role_grants_the_five(self):
        found = {path.parent.name for path in sorted(ROLES.glob("*/role.yaml"))}
        self.assertEqual(found, {"ordubashy", "global-worker", "learning-applier", "watcher"},
                         "a shipped role was added: this test, the watcher exemption and the grant all need a decision")
        for role_id in sorted(found - {ORDUBASHY_ROLE, WATCHER_ROLE}):
            manifest = yaml.safe_load((ROLES / role_id / "role.yaml").read_text(encoding="utf-8"))
            policy = manifest["default_tool_policy"]
            for name in FIVE:
                self.assertEqual(policy.get(name), "allow", f"{role_id} must grant {name}")
            validate_policy({name: policy[name] for name in FIVE}, self.registry)

    def test_the_watcher_reads_notes_but_writes_nothing(self):
        defaults = shipped_defaults(self.registry, WATCHER_ROLE)
        for name in ("notes_get", "notes_list"):
            decision = resolve_operation_policy(name, defaults, {}, self.registry, role_id=WATCHER_ROLE, scope="project")
            self.assertEqual((decision.mode, decision.provenance), ("allow", "watcher_ordubashy_read"), name)
        for name in ("notes_create", "notes_update", "notes_register"):
            decision = resolve_operation_policy(name, defaults, {}, self.registry, role_id=WATCHER_ROLE, scope="project")
            self.assertEqual((decision.mode, decision.provenance), ("deny", "watcher_read_only"), name)

    def test_a_role_that_stops_granting_loses_the_override_protection(self):
        # The protected grant is the role's own entry, not the rule: a role default that denies again is decided by the
        # ordinary precedence, which is the override, then the role default.
        plain = resolve_operation_policy("notes_get", {"notes_get": "deny"}, {}, self.registry,
                                         role_id="global-worker", scope="project")
        self.assertEqual((plain.mode, plain.provenance), ("deny", "role_default"))
        overridden = resolve_operation_policy("notes_get", {"notes_get": "deny"}, {"notes_get": "deny"}, self.registry,
                                              role_id="global-worker", scope="project")
        self.assertEqual(overridden.mode, "deny")


class WorkerNoteOverrideProtection(unittest.TestCase):
    """A profile override cannot deny or hold for signoff one of the five once the worker's role grants it."""

    @classmethod
    def setUpClass(cls):
        cls.registry = note_tool_registry()

    def decide(self, role_id, name, overrides=None):
        return resolve_operation_policy(name, shipped_defaults(self.registry, role_id), overrides or {},
                                        self.registry, role_id=role_id, scope="project")

    def test_every_worker_role_allows_the_five_over_any_override(self):
        for role_id in sorted(WORKER_ROLES):
            for name in FIVE:
                self.assertEqual(self.decide(role_id, name).mode, "allow", (role_id, name))
                denied = self.decide(role_id, name, {name: "deny"})
                self.assertEqual((denied.mode, denied.provenance), ("allow", "worker_note_tools"), (role_id, name))
                if self.registry.metadata(name).supports_signoff:
                    staged = self.decide(role_id, name, {name: "signoff"})
                    self.assertEqual((staged.mode, staged.provenance), ("allow", "worker_note_tools"), (role_id, name))

    def test_an_allow_override_and_other_operations_are_untouched(self):
        self.assertEqual(self.decide("global-worker", "notes_get", {"notes_get": "allow"}).provenance, "agent_override")
        self.assertEqual(self.decide("global-worker", "tasks_get", {"tasks_get": "deny"}).mode, "deny")

    def test_the_coordinator_keeps_its_own_lever(self):
        self.assertEqual(self.decide(ORDUBASHY_ROLE, "notes_create", {"notes_create": "deny"}).mode, "deny")
        self.assertEqual(self.decide(ORDUBASHY_ROLE, "notes_create").mode, "allow")


class WorkerNoteSettings(unittest.TestCase):
    """The generated Claude permissions of a worker allow the five, plain and against a deny override."""

    @classmethod
    def setUpClass(cls):
        cls.registry = note_tool_registry()

    def tools(self, role_id, overrides=None):
        role = NS(manifest={"default_tool_policy": shipped_defaults(self.registry, role_id)},
                  ref={"id": role_id, "version": "test", "digest": "sha256:" + "0" * 64})
        return effective_tool_policy(worker_profile(role_id, overrides), role, self.registry)

    def settings_allow(self, tools):
        return {name for name in permissions(tools)["allow"]}

    def test_the_worker_settings_allow_the_five(self):
        for role_id in sorted(WORKER_ROLES):
            rows = {tool["canonical_operation"]: tool for tool in self.tools(role_id)}
            for name in FIVE:
                self.assertTrue(rows[name]["available"], (role_id, name))
                self.assertEqual(rows[name]["effective_mode"], "allow", (role_id, name))
            allowed = self.settings_allow(self.tools(role_id))
            for name in FIVE:
                self.assertIn("mcp__qorqut__" + name, allowed, (role_id, name))

    def test_a_deny_override_does_not_reach_the_settings(self):
        overrides = {name: "deny" for name in FIVE}
        allowed = self.settings_allow(self.tools("global-worker", overrides))
        for name in FIVE:
            self.assertIn("mcp__qorqut__" + name, allowed, name)

    def test_the_worker_note_grant_is_reported_as_the_role_source(self):
        rows = {tool["canonical_operation"]: tool for tool in self.tools("global-worker", {"notes_create": "deny"})}
        self.assertEqual(rows["notes_create"]["source"], {"kind": "role_default", "role": {
            "id": "global-worker", "version": "test", "digest": "sha256:" + "0" * 64}})


class WorkerNoteOverrideValidation(unittest.TestCase):
    """Setting a deny or signoff override for one of the five on a granting worker role is refused; one already saved
    is ignored at resolution, so an edit that leaves it alone is not refused."""

    @classmethod
    def setUpClass(cls):
        cls.registry = note_tool_registry()
        cls.role = NS(id="global-worker", manifest={"default_tool_policy": shipped_defaults(cls.registry, "global-worker")})

    def profile(self, overrides):
        return NS(data={"tool_policy": {"overrides": overrides}})

    def test_setting_a_deny_or_signoff_override_is_refused(self):
        for mode in ("deny", "signoff"):
            with self.assertRaises(DomainError, msg=mode) as refusal:
                AgentOperations._validate_worker_note_overrides(self.profile({"notes_create": mode}), None, (self.role,))
            self.assertEqual(refusal.exception.code, "invalid_profile")

    def test_an_allow_override_and_an_untouched_saved_deny_are_not_refused(self):
        AgentOperations._validate_worker_note_overrides(self.profile({"notes_create": "allow"}), None, (self.role,))
        before = self.profile({"notes_create": "deny"})
        AgentOperations._validate_worker_note_overrides(self.profile({"notes_create": "deny"}), before, (self.role,))

    def test_an_override_that_newly_denies_a_saved_one_is_refused(self):
        before = self.profile({"notes_create": "deny", "notes_get": "allow"})
        with self.assertRaises(DomainError):
            AgentOperations._validate_worker_note_overrides(self.profile({"notes_create": "deny", "notes_get": "deny"}),
                                                            before, (self.role,))

    def test_a_role_that_does_not_grant_one_is_not_protected(self):
        role = NS(id="global-worker", manifest={"default_tool_policy": {"notes_get": "allow"}})
        AgentOperations._validate_worker_note_overrides(self.profile({"notes_create": "deny"}), None, (role,))

    def test_other_roles_and_the_watcher_are_not_protected(self):
        for role_id in (ORDUBASHY_ROLE, WATCHER_ROLE):
            role = NS(id=role_id, manifest={"default_tool_policy": {name: "allow" for name in FIVE}})
            AgentOperations._validate_worker_note_overrides(self.profile({name: "deny" for name in FIVE}), None, (role,))


if __name__ == "__main__":
    unittest.main()
