"""Lookup User: the test extension that buys one lookup through the paid-lookup door (docs/EXTENSION-CONTRACT.md).

Its tools are ``lookupuser_fetch``, a mutation with no approval: ``prepare`` builds the plan, ``external`` buys one
lookup through ``runtime.paid_lookups`` as the calling agent, and ``apply`` hands back what it cost and whether it
worked; and ``lookupuser_state``, a Global read that answers what the door's ``state`` answers: whether a lookup can be
bought now, the remaining balance and the most one lookup may cost, without buying one. It never holds the provider's
key. The factory and ``install`` read nothing, start nothing and contact nothing.
"""

from __future__ import annotations

import threading

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, plain

from qorqut.extensions import Extension

ID = "lookupuser"
FETCH = "lookupuser_fetch"
STATE = "lookupuser_state"
EXPOSURE = frozenset({"mcp"})
DESCRIPTION = ("Buy one outside lookup through the extension that provides paid lookups. It reads outside data and "
               "changes nothing, so it runs without the owner's approval; the lookup is paid from the owner's balance "
               "and capped by the provider's ceiling. The answer says what it cost and whether it worked.")
STATE_DESCRIPTION = ("Answer whether a paid lookup can be bought now through the extension that provides paid lookups, "
                     "the remaining balance and the most one lookup may cost. It buys nothing.")
ARGUMENTS = schema({"tool_id": {"type": "string", "minLength": 3, "maxLength": 400,
                                "description": "The provider's tool id, as its catalog gives it"},
                    "params": {"type": "object", "description": "The tool's inputs, as its catalog describes them"}},
                   ("tool_id",))


class LookupUser(Extension):
    id = ID

    def __init__(self):
        self.door = None
        self.outcomes, self.guard = {}, threading.Lock()

    def catalog(self):
        return (CatalogContribution(ID, entries=(CatalogEntry(FETCH, False, "records", EXPOSURE),
                                                 CatalogEntry(STATE, False, "read", EXPOSURE))),)

    def install(self, runtime):
        self.door = runtime.paid_lookups
        runtime.registry.register(OperationDescriptor(
            FETCH, ARGUMENTS, effect_kind="records", supports_signoff=False, scope_kinds={"global"}, exposure=EXPOSURE,
            resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context", default_mode="allow",
            description=DESCRIPTION, prepare=self.prepare, external=self.external, apply=self.apply))
        runtime.registry.register(OperationDescriptor(
            STATE, schema(), effect_kind="read", supports_signoff=False, scope_kinds={"global"}, exposure=EXPOSURE,
            resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context", external_read=True,
            default_mode="allow", description=STATE_DESCRIPTION,
            read=lambda ctx, args, options, uow: self.door.state(ctx, extension=ID)))

    # -- one lookup through the door -------------------------------------------------------------------------------
    def prepare(self, ctx, args, options, uow):
        return PlanBuilder(ctx, FETCH, args, "Buy one lookup through the paid-lookup door.").build()

    def external(self, ctx, plan):
        """Outside any transaction: the provider's slow call. Its outcome waits for ``apply`` under the plan's hash."""
        args = plain(plan.arguments)
        outcome = self.door.buy(ctx, extension=ID, tool_id=args["tool_id"], params=args.get("params") or {})
        with self.guard:
            self.outcomes[plan.payload_hash] = outcome
            while len(self.outcomes) > 64:      # an outcome whose apply never ran is not kept forever
                self.outcomes.pop(next(iter(self.outcomes)))

    def apply(self, ctx, plan, uow):
        with self.guard:
            if plan.payload_hash not in self.outcomes:
                raise DomainError("operation_failed", "The lookup was not made. Try again.", retryable=True)
            outcome = self.outcomes.pop(plan.payload_hash)
        return plain({"tool_id": outcome["tool_id"], "ok": outcome["ok"], "cost_usd": outcome["cost_usd"]})


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "Lookup User takes no configuration.")
    return LookupUser()