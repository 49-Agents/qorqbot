"""One door through which a contract extension's code buys an outside lookup, without ever holding the provider's key.

treg provides the door from its ``install``; another extension's code buys from an operation's ``external`` phase, that
is outside any database transaction. The provider is looked up when a lookup is bought, never when either extension is
installed, so the order in which extensions are installed does not matter.

A caller must be a loaded contract extension that is ``ready`` and names the provider in ``requires.extensions``. The
door does not look at the provider's per-agent switches: the caller's own switch decides which agents reach its tools,
and the provider's ceiling still limits every lookup it buys.
"""

from __future__ import annotations

from qorqut_operations.contracts import DomainError

FORBIDDEN = ("Only an installed extension that is ready and requires the extension providing paid lookups may buy a "
             "lookup.")
NOT_PROVIDED = "Paid lookups are unavailable: no extension provides them."
NOT_READY = "Paid lookups are unavailable: the extension that provides them is not ready."
SEVERAL = "Paid lookups are unavailable: more than one extension provides them."


class PaidLookups:
    """The paid-lookup door of one runtime: providers register a callable, callers buy through it.

    ``registry`` is the extension registry the runtime recorded: the caller's and the provider's status and requirements
    are read from it when a lookup is bought. ``_providers`` holds each provider's callable by extension id."""

    def __init__(self, registry):
        self.registry = registry
        self._providers = {}

    def provide(self, extension_id, buy):
        """Register the callable that buys one lookup for ``extension_id``. One provider per id."""
        if extension_id in self._providers:
            raise DomainError("invalid_installation", f"Paid lookups are already provided by {extension_id}.")
        if not callable(buy):
            raise DomainError("invalid_installation", f"The paid-lookup provider of {extension_id} is not callable.")
        self._providers[extension_id] = buy
        return self

    def buy(self, context, *, extension, tool_id, params, max_cost_usd=None) -> dict:
        """Buy one lookup for the extension ``extension``, as the agent in ``context`` and under the provider's ceiling:
        ``params`` is the tool's inputs as an object or a list.

        Refuses with ``forbidden`` when ``extension`` is not a loaded contract extension that is ``ready`` and names the
        provider in ``requires.extensions``; with ``operation_unavailable`` when no provider is installed or it is not
        ``ready``. Otherwise answers what the provider answers: ``tool_id``, ``ok``, ``status``, ``cost_usd``,
        ``call_id``, ``served_by``, ``upstream_failed`` (the provider's own report that it refused the request, for
        example ``"tasks.0.status_code=40501"``, or ``None``), ``refused`` (``None``, ``"over_ceiling"``, ``"no_funds"``
        or ``"other"``), ``body`` (the whole answer, or ``None`` when it was larger than the client read) and
        ``truncated``."""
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