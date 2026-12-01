"""The owner's rule on paid lookups: a tool call that could cost more than 1.00 US dollars waits for his approval.

One lookup can never cost more than treg's ceiling, but one tool call can make many lookups (a rank check of a large
tracker: tens of dollars). The owner's rule (28 November 2026): a tool call whose lookups could together cost more
than 1.00 US dollars waits for his approval in a Signoff; at or under 1.00 it runs. It holds for every tool of every
extension and for every agent, Ordubashy too.

``OPERATION`` is one host operation that only exists to be named by ``PlanBuilder.policy_effect``: a paid tool's
``prepare`` works out the most its call could spend and, above the bound, names it with that most in the description.
The engine decides that name's policy too (``application/engine.py``, ``_decisions`` and ``needs_signoff``), and
``policy_rule`` always holds it for the owner, so the whole call is staged as a Signoff and nothing is bought before
the owner approves. Its descriptor is exposed to ``mcp`` because every operation a ``policy_effect`` names is
authorized with the caller's own context, so the caller's source must be in its exposure; ``HOST_STAGED_OPERATIONS``
(``composition.policy``) keeps it out of every agent's tool listing and refuses a direct MCP call, and ``prepare``
refuses with ``NOT_A_TOOL`` on any other route. The paid-lookup door offers its name and the bound to extensions
(``qorqut.extension_lookups``).
"""

from __future__ import annotations

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, PolicyDecision

OPERATION = "paid_lookups_spend_approval"
# The owner's rule, 28 November 2026: a tool call whose lookups could together cost more than 1.00 US dollars waits
# for his approval in a Signoff; at or under 1.00 it runs.
ABOVE_USD = 1.00
NOT_A_TOOL = ("paid_lookups_spend_approval is not a tool: a paid tool names it when one call could cost more than "
              "1.00 US dollars.")


def needs_approval(most_usd) -> bool:
    """True only when the most a call's lookups could together cost is above the owner's bound; exactly 1.00 runs."""
    return most_usd > ABOVE_USD


def policy_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Decide ``OPERATION`` for the owner, for every role and in every scope; nothing else is decided here.

    A denied override or role default refuses the call. No ``allow`` can remove the Signoff: an approval on spending
    more than 1.00 US dollars of the owner's is the owner's own decision."""
    if name != OPERATION:
        return None
    if "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", "spend_approval_denied")
    return PolicyDecision("signoff", "spend_approval_owner")


def _not_a_tool(*_arguments):
    raise DomainError("forbidden", NOT_A_TOOL)


def register(registry):
    """Register the one operation that only exists to be named: offered to no agent, refusing every call of its own.

    ``HOST_STAGED_OPERATIONS`` (``composition.policy``) keeps it out of every agent's tool listing and refuses a
    direct MCP call; its ``prepare`` refuses with ``NOT_A_TOOL`` on any other route. It supports a Signoff because a
    paid tool's call above the bound is staged as one."""
    registry.register(OperationDescriptor(OPERATION, schema({}), exposure=frozenset({"mcp"}),
                                         prepare=_not_a_tool, apply=_not_a_tool))
