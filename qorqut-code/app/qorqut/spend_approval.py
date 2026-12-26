from __future__ import annotations

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, PolicyDecision

# Exists only to be named by `PlanBuilder.policy_effect`; `composition.policy` keeps it from agents.
OPERATION = "paid_lookups_spend_approval"
ABOVE_USD = 1.00  # exactly this much still runs
NOT_A_TOOL = ("paid_lookups_spend_approval is not a tool: a paid tool names it when one call could cost more than "
              "1.00 US dollars.")


def needs_approval(most_usd) -> bool:
    return most_usd > ABOVE_USD


def policy_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name != OPERATION:
        return None
    if "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", "spend_approval_denied")
    return PolicyDecision("signoff", "spend_approval_owner")  # an `allow` never removes the Signoff


def _not_a_tool(*_):
    raise DomainError("forbidden", NOT_A_TOOL)


def register(registry):
    # `mcp`: a policy effect's operation is authorized with the caller's own context.
    registry.register(OperationDescriptor(OPERATION, schema({}), exposure=frozenset({"mcp"}),
                                          prepare=_not_a_tool, apply=_not_a_tool))
