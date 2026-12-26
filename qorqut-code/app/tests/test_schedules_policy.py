"""Host policy rules for the unified ``schedules_*`` operations."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, new_id
from qorqut_operations.policy.resolver import PolicyResolver

sys.path.insert(0, str(Path(__file__).resolve().parent))
from private_thread_runtime import build_runtime  # noqa: E402

from qorqut.composition import policy  # noqa: E402
from qorqut.composition.catalog import builtin_registry  # noqa: E402
from qorqut.composition.policy import (HOST_POLICY_RULES, SCHEDULES_DIRECT, SCHEDULES_OPERATIONS, SCHEDULES_SIGNOFF,
                                       resolve_operation_policy)  # noqa: E402

SIGNOFF_NAMES = ("schedules_script_set",)
RECIPIENT_NAMES = ("schedules_message_snooze", "schedules_message_dismiss")
DIRECT_NAMES = (
    "schedules_session_set", "schedules_message_set", "schedules_pause", "schedules_remove", "schedules_run_now", "schedules_tasks_set",
    "schedules_list", "schedules_get", "schedules_history", *RECIPIENT_NAMES,
    "schedules_script_stop", "schedules_script_costs", "schedules_preview",
)
ALL_NAMES = (*SIGNOFF_NAMES, *DIRECT_NAMES)
READ_NAMES = ("schedules_list", "schedules_get", "schedules_history", "schedules_script_costs", "schedules_preview")
WRITE_DIRECT_NAMES = tuple(name for name in DIRECT_NAMES if name not in READ_NAMES)


def stub_registry():
    """The built-in catalog with stub descriptors for the nine unified schedule operations."""
    registry = builtin_registry()
    common = dict(scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context")
    for name in SIGNOFF_NAMES:
        registry.register(OperationDescriptor(
            name, schema({}), effect_kind="records", supports_signoff=True,
            prepare=lambda *args: None, apply=lambda *args: None, **common))
    for name in WRITE_DIRECT_NAMES:
        registry.register(OperationDescriptor(
            name, schema({}), effect_kind="records", supports_signoff=name == "schedules_session_set",
            prepare=lambda *args: None, apply=lambda *args: None, **common))
    for name in READ_NAMES:
        registry.register(OperationDescriptor(
            name, schema({}), effect_kind="read", supports_signoff=False,
            read=lambda *args: {}, **common))
    return registry


class SchedulesPolicyTests(unittest.TestCase):
    def setUp(self):
        self.registry = stub_registry()

    def decide(self, name, role="ordubashy", *, scope="global", defaults=None, overrides=None):
        return resolve_operation_policy(
            name, defaults or {}, overrides or {}, self.registry, role_id=role, scope=scope)

    def test_canonical_name_sets_match_spec(self):
        self.assertEqual(SCHEDULES_SIGNOFF, frozenset(SIGNOFF_NAMES))
        self.assertEqual(SCHEDULES_DIRECT, frozenset(DIRECT_NAMES))
        self.assertEqual(SCHEDULES_OPERATIONS, frozenset(ALL_NAMES))
        self.assertFalse(policy.WORKFLOW_RUN_REQUESTS & SCHEDULES_OPERATIONS)

    def test_rule_sits_before_profile_overrides(self):
        rules = HOST_POLICY_RULES.before_override
        self.assertIn(policy._schedules, rules)
        self.assertGreater(rules.index(policy._schedules), rules.index(policy._watcher))

    def test_ordubashy_script_set_requires_signoff_even_with_allow_override(self):
        for name in SIGNOFF_NAMES:
            for scope in ("global", "project"):
                decision = self.decide(name, "ordubashy", scope=scope)
                self.assertEqual(decision.mode, "signoff", (name, scope))
                overridden = self.decide(name, "ordubashy", scope=scope, overrides={name: "allow"})
                self.assertEqual(overridden.mode, "signoff", (name, scope))
                defaulted = self.decide(name, "ordubashy", scope=scope, defaults={name: "allow"})
                self.assertEqual(defaulted.mode, "signoff", (name, scope))

    def test_ordubashy_override_or_default_deny_still_wins(self):
        for name in ALL_NAMES:
            self.assertEqual(self.decide(name, "ordubashy", overrides={name: "deny"}).mode, "deny", name)
            self.assertEqual(self.decide(name, "ordubashy", defaults={name: "deny"}).mode, "deny", name)
            self.assertEqual(
                self.decide(name, "ordubashy", defaults={name: "deny"}, overrides={name: "allow"}).mode, "deny", name)

    def test_ordubashy_direct_writes_and_reads_are_allowed(self):
        for name in DIRECT_NAMES:
            for scope in ("global", "project"):
                self.assertEqual(self.decide(name, "ordubashy", scope=scope).mode, "allow", (name, scope))
            if name == "schedules_session_set":  # it still applies the cards made before it went without one
                self.assertEqual(self.decide(name, "ordubashy", overrides={name: "signoff"}).mode, "allow")
                continue
            # The other direct writes and reads do not support sign-off, so a signoff override cannot be saved.
            with self.assertRaises(DomainError):
                self.decide(name, "ordubashy", overrides={name: "signoff"})

    def test_other_roles_receive_no_grant_from_the_rule(self):
        for role in ("session", "learning-applier", None):
            for name in ALL_NAMES:
                if role == "global-worker" and name in RECIPIENT_NAMES:
                    continue  # the recipient of a reminder may snooze or dismiss it; the handler checks who the recipient is
                decision = self.decide(name, role)
                self.assertEqual(decision.mode, "deny", (role, name))
                if name in {"schedules_message_set", "schedules_run_now"}:
                    self.assertEqual(self.decide(name, role, overrides={name: "allow"}).mode, "deny")

    def test_snooze_and_dismiss_belong_to_the_recipient_and_the_managers_not_to_sessions_the_applier_or_the_watcher(self):
        for name in RECIPIENT_NAMES:
            for role in ("ordubashy", "global-worker"):
                self.assertEqual(self.decide(name, role).mode, "allow", (name, role))
                self.assertEqual(self.decide(name, role, overrides={name: "deny"}).mode, "deny", (name, role))
            for role in ("session", "learning-applier", "watcher", None):
                self.assertEqual(self.decide(name, role, overrides={name: "allow"}).mode, "deny", (name, role))
            self.assertNotIn(name, SCHEDULES_SIGNOFF)

    def test_no_reminder_tool_raises_a_card(self):
        for name in ("schedules_message_set", *RECIPIENT_NAMES, "schedules_remove", "schedules_pause"):
            self.assertNotIn(name, SCHEDULES_SIGNOFF)
            self.assertNotEqual(self.decide(name, "ordubashy").mode, "signoff", name)

    def test_the_watcher_reads_only(self):
        for name in WRITE_DIRECT_NAMES:
            self.assertEqual(self.decide(name, "watcher").mode, "deny", name)

    def test_owner_acts_directly_on_all_schedule_operations(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        registry = stub_registry()
        resolver = PolicyResolver(registry, None, rules=HOST_POLICY_RULES)
        owner = runtime.owner
        project_id = new_id()
        with runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO projects(id,slug,workspace,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (project_id, "sched-proj", str(Path(directory.name) / "sched-proj"), "Sched Proj",
                 "2026-12-18T00:00:00Z", "2026-12-18T00:00:00Z"))
        project_owner = InvocationContext(
            Principal(owner.principal_id, "human"),
            source="dashboard",
            project_id=project_id,
            allowed_project_ids=frozenset({project_id}),
            global_capabilities={"read_global_context"},
        )
        with runtime.database.read() as uow:
            for name in ALL_NAMES:
                descriptor = registry.get(name)
                global_decision = resolver.resolve(owner, descriptor, (), uow)
                self.assertEqual(global_decision.mode, "allow", (name, "global"))
                project_decision = resolver.resolve(project_owner, descriptor, (), uow)
                self.assertEqual(project_decision.mode, "allow", (name, "project"))


if __name__ == "__main__":
    unittest.main()
