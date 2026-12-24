"""A tool call whose paid lookups could together cost more than 1.00 US dollars waits for the owner's approval.

``qorqut.spend_approval`` is the host's operation a paid tool names from its ``prepare`` when its call is above the
bound; the engine decides that name too and stages the whole call as a Signoff. These cases run a real application
with the host's rules and the real Signoff path, and a test tool standing for an extension's paid lookup: it supports
a Signoff, takes the most its call could spend as ``most_usd``, names the approval operation through the paid-lookup
door when the door says the call is above the bound, and records in ``apply`` that it ran and with what.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, ref, schema
from qorqut_operations.contracts import ChangeSet, DomainError, InvocationOptions, PolicyDecision, new_id, plain
from qorqut_operations.storage.repositories import decode_row

sys.path.insert(0, str(Path(__file__).resolve().parent))
from private_thread_runtime import Policy, build_runtime  # noqa: E402

from qorqut import spend_approval  # noqa: E402
from qorqut.agents.resolver import effective_tool_policy  # noqa: E402
from qorqut.composition.policy import resolve_operation_policy  # noqa: E402
from qorqut.extension_lookups import PaidLookups  # noqa: E402
from qorqut.transport.mcp import RegisteredAgentCaller  # noqa: E402

TOOL = "test_paid_lookup"
ARGUMENTS = schema({"most_usd": {"type": "number", "minimum": 0}}, ("most_usd",))
COST = "Could buy up to {most_usd} US dollars of lookups."


class HostRules(Policy):
    """The host's own rules for each agent of the fixture: its role's defaults and its overrides, decided by
    ``resolve_operation_policy`` over ``HOST_POLICY_RULES``. An approved proposal's proposer is rebuilt here too."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.agents, self.contexts = {}, {}

    def add(self, context, *, role, defaults=None, overrides=None):
        self.agents[context.principal_id] = (role, dict(defaults or {}), dict(overrides or {}))
        self.contexts[context.principal_id] = context
        return context

    def resolve(self, ctx, descriptor, targets, uow):
        role, defaults, overrides = self.agents.get(ctx.principal_id, ("learning-applier", {}, {}))
        decision = resolve_operation_policy(descriptor.name, defaults, overrides,
                                            self.runtime.application.registry, role_id=role, scope="global")
        return PolicyDecision(decision.mode, decision.provenance, {
            **descriptor.global_capability_evidence(ctx.global_capabilities), "role": role})

    def context_for(self, principal_id, *, project_id, review_project_id, uow, initiated_by_principal_id=None,
                    job_id=None):
        return self.contexts[principal_id]


class SpendApprovalCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = build_runtime(Path(temporary.name) / "store")
        self.addCleanup(self.runtime.database.close)
        self.door = PaidLookups(NS())
        self.ran = []
        self.rules = HostRules(self.runtime)
        self.runtime.application.policy = self.rules
        spend_approval.register(self.runtime.application.registry)
        self.runtime.application.registry.register(OperationDescriptor(
            TOOL, ARGUMENTS, effect_kind="records", supports_signoff=True, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", exposure=frozenset({"mcp"}),
            resolve_namespace=lambda ctx, args: "global", description="A paid lookup",
            prepare=self.prepare, apply=self.apply))
        self.worker = self.rules.add(self.runtime.worker, role="learning-applier", defaults={TOOL: "allow"})
        self.coordinator = self.rules.add(self.runtime.coordinator, role="ordubashy", defaults={TOOL: "allow"})

    # -- the test tool standing for an extension's paid lookup --

    def prepare(self, context, arguments, options, uow):
        """Name the owner's approval through the door when this call could spend more than the bound."""
        builder = PlanBuilder(context, TOOL, arguments, "A paid lookup", namespace="global",
                              affected_scope={"kind": "global"})
        row = uow.connection.execute("SELECT * FROM installation WHERE id='service'").fetchone()
        resource = builder.expect(ref("installation", "service", None, tables=builder.tables), decode_row(row))
        if self.door.needs_approval(arguments["most_usd"]):
            builder.policy_effect(resource, self.door.approval_operation,
                                  COST.format(most_usd=arguments["most_usd"]))
        return builder.build()

    def apply(self, context, plan, uow):
        self.ran.append(plain(plan.arguments))
        return {"ran": True}

    # -- what the cases read and do --

    def call(self, *, ctx=None, most_usd=1.01):
        return self.runtime.application.invoke(ctx or self.worker, TOOL, {"most_usd": most_usd},
                                               InvocationOptions(idempotency_key=new_id()))

    def signoff_rows(self):
        with self.runtime.database.read() as uow:
            return [decode_row(row) for row in uow.connection.execute(
                "SELECT * FROM signoffs ORDER BY created_at, id").fetchall()]

    def held(self, ctx=None):
        result = self.call(ctx=ctx, most_usd=1.01)
        self.assertEqual(result.status, "signoff_required", plain(result.error) if result.error else None)
        rows = self.signoff_rows()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def approve(self, row):
        result = self.runtime.signoffs.review(self.runtime.owner, row["id"], decision="approve",
            proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
            expected_status_revision=row["status_revision"], idempotency_key=new_id())
        self.assertEqual(result.status, "accepted", plain(result.error) if result.error else None)
        self.runtime.signoffs.run_one(row["id"])
        with self.runtime.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (row["id"],)).fetchone())

    def offered(self, role):
        profile = NS(data={"tool_policy": {"overrides": {}}, "plugins": [], "role": {"id": role}}, revision=1,
                     scope=NS(global_capabilities={"read_global_context"}))
        return {tool["canonical_operation"] for tool in effective_tool_policy(
            profile, NS(manifest={"default_tool_policy": {}}, ref=role), self.runtime.application.registry)}

    # -- F.1 and F.2: at or under the bound the call runs at once --

    def test_a_call_whose_lookups_could_cost_less_than_the_bound_runs_at_once(self):
        result = self.call(most_usd=0.50)
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        self.assertEqual(self.ran, [{"most_usd": 0.50}])
        self.assertEqual(self.signoff_rows(), [])

    def test_a_call_whose_lookups_could_cost_exactly_the_bound_runs_at_once(self):
        result = self.call(most_usd=1.00)
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        self.assertEqual(self.ran, [{"most_usd": 1.00}])
        self.assertEqual(self.signoff_rows(), [])

    # -- F.3: above the bound the whole call is held for the owner --

    def test_a_call_above_the_bound_is_held_for_the_owner_with_its_arguments(self):
        row = self.held()
        plan = ChangeSet.from_bytes(row["change_set"], expected_hash=row["payload_hash"])
        self.assertEqual(plain(plan.arguments), {"most_usd": 1.01})
        self.assertEqual([plain(change.values)["description"] for change in plan.changes
                          if change.action == "policy_effect"],
                         [COST.format(most_usd=1.01)])
        self.assertEqual(self.ran, [])

    # -- F.4: the coordinator's own call is held too --

    def test_the_coordinators_call_above_the_bound_is_held_too(self):
        self.held(ctx=self.coordinator)
        self.assertEqual(self.ran, [])

    # -- F.5: no allow override or role default removes the Signoff --

    def test_an_allow_override_never_removes_the_owners_approval(self):
        self.rules.add(self.worker, role="learning-applier", defaults={TOOL: "allow"},
                       overrides={spend_approval.OPERATION: "allow"})
        self.held()
        self.assertEqual(self.ran, [])

    def test_an_allow_role_default_never_removes_the_owners_approval(self):
        self.rules.add(self.worker, role="learning-applier",
                       defaults={TOOL: "allow", spend_approval.OPERATION: "allow"})
        self.held()
        self.assertEqual(self.ran, [])

    # -- F.6: a denied approval refuses the call --

    def test_a_denied_spend_approval_refuses_the_call(self):
        self.rules.add(self.worker, role="learning-applier", defaults={TOOL: "allow"},
                       overrides={spend_approval.OPERATION: "deny"})
        result = self.call(most_usd=1.01)
        self.assertEqual(result.status, "error")
        self.assertEqual(plain(result.error)["code"], "policy_denied")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.signoff_rows(), [])

    # -- F.7: the owner's approval runs the call once, with the same arguments --

    def test_the_owners_approval_runs_the_call_once_with_the_same_arguments(self):
        applied = self.approve(self.held())
        self.assertEqual(applied["state"], "applied", applied["error_json"])
        self.assertEqual(self.ran, [{"most_usd": 1.01}])

    # -- F.8: no agent sees it; a direct call is refused --

    def test_no_agent_sees_the_approval_operation_and_a_direct_call_is_refused(self):
        for role in ("session", "ordubashy", "learning-applier"):
            self.assertNotIn(spend_approval.OPERATION, self.offered(role), role)
        descriptor = self.runtime.application.registry.get(spend_approval.OPERATION)
        self.assertFalse(RegisteredAgentCaller.exposes(descriptor))
        result = self.runtime.application.invoke(self.worker, spend_approval.OPERATION, {},
                                                 InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "error")
        with self.assertRaises(DomainError) as refused:
            descriptor.prepare(self.worker, {}, InvocationOptions(), None)
        self.assertEqual((refused.exception.code, refused.exception.message),
                         ("forbidden", spend_approval.NOT_A_TOOL))
        self.assertEqual(self.ran, [])
        self.assertEqual(self.signoff_rows(), [])

    # -- F.9: the door offers the name, the bound and the answer --

    def test_the_door_offers_the_name_the_bound_and_needs_approval(self):
        self.assertEqual(self.door.approval_operation, "paid_lookups_spend_approval")
        self.assertEqual(self.door.approval_above_usd, 1.00)
        for most, expected in ((0.50, False), (1.00, False), (1.01, True)):
            self.assertIs(self.door.needs_approval(most), expected, most)
        with self.assertRaises(AttributeError):
            self.door.approval_above_usd = 2


if __name__ == "__main__":
    unittest.main()
