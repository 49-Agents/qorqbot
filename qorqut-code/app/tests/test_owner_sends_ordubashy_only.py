"""What reaches other people in the owner's name is proposed by Ordubashy alone.

A worker holds no tool that proposes an email, a message or a calendar invitation: it sends Ordubashy the request and he
prepares the whole Signoff. WhatsApp and Slack were his already (their own tests); here are the two mail extensions, the
calendar invitation, and the refusal text that tells a refused caller what to do instead."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

for _extension in ("fastmail", "google"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / _extension / "code"))

from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, PolicyDecision
from qorqut_operations.policy.resolver import AgentPolicyBasis, PolicyResolver

from qorqut.composition import policy
from qorqut.composition.catalog import add_extension_hooks
from qorqut.composition.policy import HOST_POLICY_RULES, resolve_operation_policy
from qorqut.extensions import OWNER_SENDS_REFUSAL, owner_sends_decision

from qorqut_fastmail import operations as fastmail_operations
from qorqut_fastmail.extension import Fastmail
from qorqut_google.gmail import hooks as gmail_hooks
from qorqut_google.gmail.operations import SENDING as GMAIL_SENDING

OTHERS = ("global-worker", "learning-applier", None)


def fastmail_registry():
    extension = Fastmail()
    registry = OperationRegistry(fastmail_operations.catalog_entries())
    add_extension_hooks(registry, capabilities=extension.global_capabilities(), policy_rules=extension.policy_rules(),
                        operation_guidance=extension.operation_guidance(),
                        global_discovery=extension.global_discovery_operations())
    return registry


class TheRuleTests(unittest.TestCase):
    def test_every_role_but_ordubashy_is_refused_with_what_to_do_instead(self):
        self.assertIsNone(owner_sends_decision("ordubashy"))
        for role in OTHERS:
            decision = owner_sends_decision(role)
            self.assertEqual((decision.mode, decision.provenance), ("deny", "owner_sends_ordubashy_only"), role)
            self.assertEqual(decision.binding["refusal"], OWNER_SENDS_REFUSAL)
        self.assertIn("agents_message_send", OWNER_SENDS_REFUSAL)

    def test_a_worker_cannot_propose_a_fastmail_send_whatever_its_settings_say(self):
        registry = fastmail_registry()
        for name in fastmail_operations.SENDING:
            for defaults, overrides in (({}, {}), ({}, {name: "allow"}), ({}, {name: "signoff"}), ({name: "signoff"}, {})):
                for role in OTHERS:
                    decision = resolve_operation_policy(name, defaults, overrides, registry, role_id=role, scope="global")
                    self.assertEqual((decision.mode, decision.provenance), ("deny", "owner_sends_ordubashy_only"),
                                     (name, role, defaults, overrides))
            self.assertEqual(resolve_operation_policy(name, {}, {}, registry, role_id="ordubashy", scope="global").mode,
                             "signoff", name)

    def test_a_worker_still_reads_and_organizes_fastmail_where_its_settings_allow(self):
        registry = fastmail_registry()
        for name in (*fastmail_operations.READS, *(set(fastmail_operations.MUTATIONS) - fastmail_operations.SENDING)):
            decision = resolve_operation_policy(name, {}, {name: "allow"}, registry, role_id="global-worker", scope="global")
            self.assertEqual((decision.mode, decision.provenance), ("allow", "agent_override"), name)

    def test_a_worker_cannot_propose_a_gmail_send_whatever_its_settings_say(self):
        for name in GMAIL_SENDING:
            for overrides in ({}, {name: "allow"}, {name: "signoff"}):
                for role in OTHERS:
                    decision = gmail_hooks.sending_policy(name, {}, overrides, None, role_id=role, scope="global", resolve=None)
                    self.assertEqual((decision.mode, decision.provenance), ("deny", "owner_sends_ordubashy_only"), (name, role))
            decision = gmail_hooks.sending_policy(name, {}, {}, None, role_id="ordubashy", scope="global", resolve=None)
            self.assertEqual((decision.mode, decision.provenance), ("signoff", "gmail_owner_approval"))

    def test_the_calendar_invitation_is_decided_before_any_override_and_before_the_extensions(self):
        self.assertEqual(policy.CORE_OWNER_SENDS, frozenset({"calendar_event_invite"}))
        rules = HOST_POLICY_RULES.before_override
        self.assertLess(rules.index(policy._owner_sends), rules.index(policy._extension_policy))
        for role in OTHERS:
            decision = policy._owner_sends("calendar_event_invite", {}, {"calendar_event_invite": "allow"}, None,
                                           role_id=role, scope="global", resolve=None)
            self.assertEqual((decision.mode, decision.provenance), ("deny", "owner_sends_ordubashy_only"), role)
        self.assertIsNone(policy._owner_sends("calendar_event_invite", {}, {}, None, role_id="ordubashy", scope="global",
                                              resolve=None))
        self.assertIsNone(policy._owner_sends("calendar_event_create", {}, {}, None, role_id="global-worker", scope="global",
                                              resolve=None))


class TheRefusalReachesTheCallerTests(unittest.TestCase):
    """The worker that calls a sending tool anyway is told to message Ordubashy, not only that a policy denied it."""

    def decision(self, role):
        registry = fastmail_registry()
        basis = AgentPolicyBasis(defaults={}, overrides={"fastmail_send": "allow"}, role={"id": role}, revision=3)
        resolver = PolicyResolver(registry, SimpleNamespace(policy_basis=lambda context, uow: basis,
                                                            plugin_declares=lambda *a: True), rules=HOST_POLICY_RULES)
        descriptor = SimpleNamespace(name="fastmail_send", global_capability=fastmail_operations.CAPABILITY,
                                     plugin_requirement=None, global_capability_evidence=lambda capabilities: {})
        context = SimpleNamespace(principal_id="agent", project_id=None,
                                  global_capabilities=frozenset({fastmail_operations.CAPABILITY}))
        return resolver._agent_decision(context, descriptor, SimpleNamespace(writable=True))

    def test_the_resolver_keeps_the_refusal_text_of_a_denial_and_adds_none_to_a_grant(self):
        refused = self.decision("global-worker")
        self.assertEqual((refused.mode, refused.provenance, refused.binding["refusal"]),
                         ("deny", "owner_sends_ordubashy_only", OWNER_SENDS_REFUSAL))
        held = self.decision("ordubashy")
        self.assertEqual(held.mode, "signoff")
        self.assertNotIn("refusal", held.binding)

    def authorize(self, decision):
        application = SimpleNamespace(policy=SimpleNamespace(resolve=lambda *a: decision))
        context = SimpleNamespace(delegation_assignment_id=None, owner_session_project_id=None, source="mcp",
                                  project_id=None, principal_kind="agent", principal_id="agent")
        descriptor = SimpleNamespace(exposure={"mcp"}, owner_only=False, plugin_requirement=None, global_capability="x",
                                     supports_signoff=True, project_policy=None)
        return Application.authorize(application, context, descriptor, (), None, namespace="global")

    def test_the_engine_gives_the_rules_text_as_the_error_and_the_usual_one_otherwise(self):
        with self.assertRaises(DomainError) as raised:
            self.authorize(PolicyDecision("deny", "owner_sends_ordubashy_only", {"refusal": OWNER_SENDS_REFUSAL}))
        self.assertEqual((raised.exception.code, str(raised.exception.message)), ("policy_denied", OWNER_SENDS_REFUSAL))
        with self.assertRaises(DomainError) as raised:
            self.authorize(PolicyDecision("deny", "fallback"))
        self.assertEqual((raised.exception.code, str(raised.exception.message)),
                         ("policy_denied", "Operation is denied by the active policy"))


if __name__ == "__main__":
    unittest.main()
