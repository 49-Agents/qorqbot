"""The ``google`` extension: the owner's own Google key, set up by Ordubashy, used by Gmail through the built-in email engine and by Google Calendar.

Selected in every installation and dormant until the owner asks Ordubashy to connect Google: no tool but the two set-up tools
exists for anyone, nothing contacts Google, and nothing is saved. ``setup.py`` is the lifecycle, ``store.py`` the one private
key file, ``routes.py`` the owner's Connections card; the Gmail tools are lane E's ``gmail`` package, composed here through
``Gmail(host)``: ``host`` is this object and offers ``connection()``, ``engine()`` and ``agent_id()``.
"""
from __future__ import annotations

import importlib
from pathlib import Path

from qorqut.extensions import Assets, CalendarProvider, Extension
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError

from . import setup, text
from .calendar import Calendar

MCP = frozenset({"mcp"})


def _gmail(host):
    """The Gmail tools, or None when this package has none (the extension then offers set-up alone)."""
    try:
        module = importlib.import_module(".gmail", __package__)
    except ModuleNotFoundError as problem:
        if problem.name not in {f"{__package__}.gmail", f"{__package__}"}:
            raise
        return None
    factory = getattr(module, "Gmail", None)
    return factory(host) if factory is not None else None


class Google(Extension):
    id = "google"

    def __init__(self, *, engine=None, transport=None):
        self.runtime = self.setup = None
        self._engine, self._transport = engine, transport      # tests replace both; the host's own are used otherwise
        self.gmail = _gmail(self)
        self.calendar = Calendar()

    # -- what the Gmail tools may ask of this extension (the D <-> E interface) ----------------------------------------------
    def connection(self) -> dict | None:
        """The public connection record plus ``account_id`` (the engine's id of the Gmail account); None when not connected."""
        return self.setup.connection() if self.setup is not None else None

    def engine(self):
        """The built-in email engine's client."""
        if self._engine is not None:
            return self._engine
        if self.runtime is None:
            raise DomainError("operation_unavailable", "The mail engine is not available")
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def agent_id(self) -> str | None:
        """The Ordubashy the connection is bound to."""
        connection = self.connection()
        return connection["agent_id"] if connection else None

    # -- declarations --------------------------------------------------------------------------------------------------------------
    def _gmail_hook(self, name, empty):
        method = getattr(self.gmail, name, None) if self.gmail is not None else None
        return method() if method is not None else empty

    def catalog(self):
        # One contribution: two contributions with the owner name of this extension are refused.
        contributions = tuple(self._gmail_hook("catalog", ()))
        own = (CatalogEntry(text.START_TOOL, True, "records", MCP), CatalogEntry(text.SETUP_TOOL, False, "records", MCP))
        return (CatalogContribution(self.id,
                                    entries=(*own, *(entry for item in contributions for entry in item.entries)),
                                    descriptors=tuple(item for found in contributions for item in found.descriptors),
                                    review_exceptions=tuple(item for found in contributions for item in found.review_exceptions)),)

    def policy_rules(self):
        return {text.START_TOOL: setup.start_policy, text.SETUP_TOOL: setup.setup_policy, **self._gmail_hook("policy_rules", {})}

    def global_discovery_operations(self):
        return (text.START_TOOL, *self._gmail_hook("global_discovery_operations", ()))

    def global_capabilities(self):
        return tuple(self._gmail_hook("global_capabilities", ()))

    def private_signoffs(self):
        return dict(self._gmail_hook("private_signoffs", {}))

    # The Gmail send-status callback reads the jobs a held mail started and nothing else.
    signoff_outcome_tables = frozenset({"jobs"})

    def signoff_outcomes(self):
        return dict(self._gmail_hook("signoff_outcomes", {}))

    def operation_guidance(self):
        return dict(self._gmail_hook("operation_guidance", {}))

    def error_statuses(self):
        return dict(self._gmail_hook("error_statuses", {}))

    def calendar_providers(self):
        return (CalendarProvider("google", self.calendar, connections=self.calendar.connections, sends_invitations=True),)

    def mail_accounts(self):
        """The Gmail account for the built-in engine, asked after every engine start; ``()`` while not connected."""
        return self.setup.accounts() if self.setup is not None else ()

    def assets(self):
        directory = Path(__file__).parent / "assets"
        scripts = tuple(name for name in ("gmail.js",) if (directory / name).is_file())
        return Assets(directory, scripts=scripts) if scripts else None

    def install(self, runtime):
        self.runtime = runtime
        folder = runtime.extension_private(self.id)
        self.calendar.bind(folder)
        self.setup = setup.Setup(folder, setup.RuntimeHost(runtime, self.gmail), engine=self.engine, transport=self._transport)
        setup.StartTool(runtime.application, self.setup).register(runtime.registry)
        setup.SetupTool(runtime.application, self.setup).register(runtime.registry)
        if self.gmail is not None:
            self.gmail.register(runtime)

    def owner_routes(self):
        from . import routes
        return routes.owner_routes(self)


def create(config=None):
    if config is not None and (not isinstance(config, dict) or config):
        raise DomainError("invalid_installation", "The Google extension takes an empty configuration; its key is set up by Ordubashy")
    return Google()

