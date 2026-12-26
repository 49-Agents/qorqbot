"""Extensions buy here outside any database transaction; a call held for approval buys in `apply`, never `external`."""

from __future__ import annotations

from collections.abc import Mapping

from qorqut import spend_approval
from qorqut_operations.contracts import DomainError

FORBIDDEN = ("Only an installed extension that is ready and requires the extension providing paid lookups may buy a "
             "lookup.")
NOT_PROVIDED = "Paid lookups are unavailable: no extension provides them."
NOT_READY = "Paid lookups are unavailable: the extension that provides them is not ready."
SEVERAL = "Paid lookups are unavailable: more than one extension provides them."
UNREPORTED = "Paid lookups did not report their state."


def _report(provider, ready, reason=None, balance_usd=None, ceiling_usd=None) -> dict:
    return {"provider": provider, "ready": ready, "reason": reason, "balance_usd": balance_usd,
            "ceiling_usd": ceiling_usd}


class PaidLookups:
    def __init__(self, registry):
        self.registry = registry
        self._providers = {}  # extension id -> (buy, state or None)

    @property
    def approval_operation(self):
        return spend_approval.OPERATION

    @property
    def approval_above_usd(self):
        return spend_approval.ABOVE_USD

    def needs_approval(self, most_usd) -> bool:
        return spend_approval.needs_approval(most_usd)

    def provide(self, extension_id, buy, *, state=None):
        problem = None
        if extension_id in self._providers:
            problem = f"Paid lookups are already provided by {extension_id}."
        elif not callable(buy):
            problem = f"The paid-lookup provider of {extension_id} is not callable."
        elif state is not None and not callable(state):
            problem = f"The paid-lookup state of {extension_id} is not callable."
        if problem:
            raise DomainError("invalid_installation", problem)
        self._providers[extension_id] = buy, state
        return self

    def buy(self, context, *, extension, tool_id, params, max_cost_usd=None) -> dict:
        """`context` needs only `agent_id` (None when no agent started the work); threads may buy at once."""
        provider_id, reason = self._sole()
        if reason or not self._provider_ready(extension, provider_id):
            raise DomainError("operation_unavailable", reason or NOT_READY)
        return self._providers[provider_id][0](context, extension=extension, tool_id=tool_id, params=params,
                                               max_cost_usd=max_cost_usd)

    def state(self, context, *, extension) -> dict:
        """Buys and writes nothing; a missing or ambiguous provider is answered, not raised."""
        provider_id, reason = self._sole()
        if reason:
            return _report(None, False, reason)
        if not self._provider_ready(extension, provider_id):
            return _report(provider_id, False, NOT_READY)
        report = self._providers[provider_id][1]
        if report is None:
            return _report(provider_id, True)
        answer = report(context)
        if not isinstance(answer, Mapping):
            raise DomainError("operation_unavailable", UNREPORTED)
        return _report(provider_id, bool(answer.get("ready")),
                       *map(answer.get, ("reason", "balance_usd", "ceiling_usd")))

    def _sole(self):
        """(provider id, None), or (None, why there is not exactly one)."""
        if len(self._providers) != 1:
            return None, SEVERAL if self._providers else NOT_PROVIDED
        return next(iter(self._providers)), None

    def _provider_ready(self, extension, provider_id) -> bool:
        """Raises `forbidden` for a caller that may not buy."""
        caller = self._entry(extension)
        if (caller is None or caller.manifest is None or caller.status != "ready"
                or extension not in self.registry.loaded
                or provider_id not in caller.manifest.requires_extensions):
            raise DomainError("forbidden", FORBIDDEN)
        provider = self._entry(provider_id)
        return provider is not None and provider.status == "ready"

    def _entry(self, extension_id):
        try:
            return self.registry.get(extension_id)
        except DomainError:  # removed or never installed
            return None
