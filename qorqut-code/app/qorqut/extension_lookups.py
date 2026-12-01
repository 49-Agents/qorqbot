"""One door through which a contract extension's code buys an outside lookup, without ever holding the provider's key.

treg provides the door from its ``install``. Another extension's code buys from an operation's ``external`` phase or
from its own background service, in both cases outside any database transaction. A background service buys on behalf of
the agent whose tool call started the work, and names that agent in the context it passes. The provider is looked up
when a lookup is bought, never when either extension is installed, so the order in which extensions are installed does
not matter.

A caller must be a loaded contract extension that is ``ready`` and names the provider in ``requires.extensions``. The
door does not look at the provider's per-agent switches: the caller's own switch decides which agents reach its tools,
and the provider's ceiling still limits every lookup it buys.

``state`` answers whether a lookup can be bought now, what is left to spend and the most one lookup may cost. It buys
nothing and writes nothing.

A tool call whose lookups could together cost more than ``approval_above_usd`` (1.00 US dollars) waits for the owner's
approval: the tool's ``prepare`` works out the most the call could spend and, when ``needs_approval`` answers true,
names ``approval_operation`` with ``PlanBuilder.policy_effect``, saying the most in its description. Qorqbot then
holds the whole call as a Signoff, for every agent, and buys nothing before the owner approves. Such a tool supports a
Signoff, and buys from its ``apply`` or from its own background service, never from ``external``, which runs only for
a call that needs no Signoff.
"""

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


def _report(provider, ready, reason, balance_usd=None, ceiling_usd=None) -> dict:
    """The door's answer, always these five fields in this order."""
    return {"provider": provider, "ready": ready, "reason": reason, "balance_usd": balance_usd,
            "ceiling_usd": ceiling_usd}


class PaidLookups:
    """The paid-lookup door of one runtime: providers register a callable, callers buy through it.

    ``registry`` is the extension registry the runtime recorded: the caller's and the provider's status and requirements
    are read from it when a lookup is bought. ``_providers`` holds each provider's buying callable by extension id, and
    ``_states`` the callable that reports whether one can be bought. ``approval_operation``, ``approval_above_usd`` and
    ``needs_approval`` tell a tool when its call must be held for the owner instead of running."""

    def __init__(self, registry):
        self.registry = registry
        self._providers = {}
        self._states = {}

    @property
    def approval_operation(self):
        """The host operation a tool names with ``PlanBuilder.policy_effect`` when its call is held for the owner."""
        return spend_approval.OPERATION

    @property
    def approval_above_usd(self):
        """The most a call's lookups could together cost and still run without the owner's approval."""
        return spend_approval.ABOVE_USD

    def needs_approval(self, most_usd) -> bool:
        """Whether a call whose lookups could together cost ``most_usd`` waits for the owner's approval in a Signoff."""
        return spend_approval.needs_approval(most_usd)

    def provide(self, extension_id, buy, *, state=None):
        """Register the callable that buys one lookup for ``extension_id``, and the callable that reports whether one
        can be bought now. One provider per id."""
        if extension_id in self._providers:
            raise DomainError("invalid_installation", f"Paid lookups are already provided by {extension_id}.")
        if not callable(buy):
            raise DomainError("invalid_installation", f"The paid-lookup provider of {extension_id} is not callable.")
        if state is not None and not callable(state):
            raise DomainError("invalid_installation", f"The paid-lookup state of {extension_id} is not callable.")
        self._providers[extension_id] = buy
        if state is not None:
            self._states[extension_id] = state
        return self

    def buy(self, context, *, extension, tool_id, params, max_cost_usd=None) -> dict:
        """Buy one lookup for the extension ``extension``, as the agent in ``context`` and under the provider's ceiling:
        ``params`` is the tool's inputs as an object or a list.

        ``context`` is the calling operation's context, or, when a background service buys, any object whose
        ``agent_id`` is the id of the agent whose call started the work (``None`` when no agent did); the door and its
        provider read nothing else from it. Several threads may buy at once: each purchase is answered and recorded on
        its own.

        Refuses with ``forbidden`` when ``extension`` is not a loaded contract extension that is ``ready`` and names the
        provider in ``requires.extensions``; with ``operation_unavailable`` when no provider is installed or it is not
        ``ready``. Otherwise answers what the provider answers: ``tool_id``, ``ok``, ``status``, ``cost_usd``,
        ``call_id``, ``served_by``, ``upstream_failed`` (the provider's own report that it refused the request, for
        example ``"tasks.0.status_code=40501"``, or ``None``), ``refused`` (``None``, ``"over_ceiling"``, ``"no_funds"``
        or ``"other"``), ``error`` (the provider's own short word for a refusal, for example
        ``"async_resource_not_owned"``, or ``None``), ``body`` (the whole answer, or ``None`` when it was larger than the
        client read) and ``truncated``."""
        provider_id = self._provider()
        caller = self._entry(extension)
        if (caller is None or caller.manifest is None or caller.status != "ready"
                or extension not in self.registry.loaded
                or provider_id not in caller.manifest.requires_extensions):
            raise DomainError("forbidden", FORBIDDEN)
        provider = self._entry(provider_id)
        if provider is None or provider.status != "ready":
            raise DomainError("operation_unavailable", NOT_READY)
        return self._providers[provider_id](context, extension=extension, tool_id=tool_id, params=params,
                                            max_cost_usd=max_cost_usd)

    def state(self, context, *, extension) -> dict:
        """Answer whether a lookup can be bought now for the extension ``extension``: ``provider`` (its id, or
        ``None``), ``ready``, ``reason`` (one sentence, or ``None``), ``balance_usd`` and ``ceiling_usd`` (the most one
        lookup may cost, or ``None``), always in this order. It buys nothing and writes nothing. ``context`` is as for
        ``buy``.

        With no provider, or more than one, it answers that instead of raising. With one provider, ``extension`` must be
        a loaded contract extension that is ``ready`` and names the provider in ``requires.extensions``, as ``buy``
        asks; otherwise it refuses with ``forbidden``. The provider's own report is asked only when its entry is
        ``ready`` and it brought a ``state`` callable."""
        if not self._providers:
            return _report(None, False, NOT_PROVIDED)
        if len(self._providers) > 1:
            return _report(None, False, SEVERAL)
        provider_id = next(iter(self._providers))
        caller = self._entry(extension)
        if (caller is None or caller.manifest is None or caller.status != "ready"
                or extension not in self.registry.loaded
                or provider_id not in caller.manifest.requires_extensions):
            raise DomainError("forbidden", FORBIDDEN)
        provider = self._entry(provider_id)
        if provider is None or provider.status != "ready":
            return _report(provider_id, False, NOT_READY)
        report = self._states.get(provider_id)
        if not callable(report):
            return _report(provider_id, True, None)
        answer = report(context)
        if not isinstance(answer, Mapping):
            raise DomainError("operation_unavailable", UNREPORTED)
        return _report(provider_id, bool(answer.get("ready")), answer.get("reason"), answer.get("balance_usd"),
                       answer.get("ceiling_usd"))

    def _provider(self) -> str:
        """The one provider's id; a second provider is a configuration the door refuses to choose between."""
        if not self._providers:
            raise DomainError("operation_unavailable", NOT_PROVIDED)
        if len(self._providers) > 1:
            raise DomainError("operation_unavailable", SEVERAL)
        return next(iter(self._providers))

    def _entry(self, extension_id):
        try:
            return self.registry.get(extension_id)
        except DomainError:            # removed or never installed: for the caller, a refusal, not a fault of the door
            return None