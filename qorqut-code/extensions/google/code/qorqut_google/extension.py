"""The ``google`` extension: the owner's own Google key, set up by Ordubashy, used by Gmail through the built-in email engine and by
Google Calendar.

Google is a built-in extension under the extension contract (``docs/EXTENSION-CONTRACT.md``): Qorqbot finds its folder at start,
draws its card from the manifest and reads its status from the files of its private folder alone. Being found, loaded and installed
reads no key, starts nothing and contacts nothing; no tool but the two set-up tools is offered to anyone until the owner has
connected Google, and nothing is saved until the owner asks Ordubashy to connect it. ``setup.py`` is the lifecycle and the contract's
set-up handler, ``store.py`` the private files, the Gmail tools are the ``gmail`` package, composed here through ``Gmail(host)``:
``host`` is this object and offers ``connections()``, ``engine()`` and ``agent_id()``.
"""
from __future__ import annotations

from functools import partial
from pathlib import Path

from qorqut.extensions import Assets, CalendarProvider, Extension, OwnerRoute
from qorqut.outbound_files.mail import owner_route
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError

from . import setup, text
from .calendar import Calendar
from .gmail import Gmail
from .gmail.client import GmailClient
from .gmail.contacts import newest_mail

ID = "google"
MCP = frozenset({"mcp"})


class Google(Extension):
    id = ID

    def __init__(self, *, engine=None, transport=None):
        self.runtime = self.setup = None
        self._engine, self._transport = engine, transport      # tests replace both; the host's own are used otherwise
        self.gmail = Gmail(self)
        self.calendar = Calendar()

    # -- what the Gmail tools may ask of this extension (the D <-> E interface) ----------------------------------------------
    def connections(self) -> tuple:
        """The public record of every connected account plus its ``account_id`` (the engine's id of the Gmail account)."""
        return self.setup.connections() if self.setup is not None else ()

    def connection(self) -> dict | None:
        """The first connected account's record; None when not connected."""
        return next(iter(self.connections()), None)

    def engine(self):
        """The built-in email engine's client."""
        if self._engine is not None:
            return self._engine
        if self.runtime is None:
            raise DomainError("operation_unavailable", "The mail engine is not available")
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def agent_id(self) -> str | None:
        """The Ordubashy the connections are bound to."""
        connection = self.connection()
        return connection["agent_id"] if connection else None

    # -- declarations --------------------------------------------------------------------------------------------------------------
    def catalog(self):
        # One contribution: two contributions with the owner name of this extension are refused.
        gmail = self.gmail.catalog()
        own = (CatalogEntry(text.START_TOOL, True, "records", MCP), CatalogEntry(text.SETUP_TOOL, False, "records", MCP))
        return (CatalogContribution(self.id,
                                    entries=(*own, *(entry for item in gmail for entry in item.entries)),
                                    descriptors=tuple(item for found in gmail for item in found.descriptors),
                                    review_exceptions=tuple(item for found in gmail for item in found.review_exceptions)),)

    def policy_rules(self):
        return {text.START_TOOL: setup.start_policy, text.SETUP_TOOL: setup.setup_policy, **self.gmail.policy_rules()}

    def global_discovery_operations(self):
        return (text.START_TOOL, *self.gmail.global_discovery_operations())

    def global_capabilities(self):
        return tuple(self.gmail.global_capabilities())

    def private_signoffs(self):
        return dict(self.gmail.private_signoffs())

    # The Gmail send-status callback reads the jobs a held mail started and nothing else.
    signoff_outcome_tables = frozenset({"jobs"})

    def signoff_outcomes(self):
        return dict(self.gmail.signoff_outcomes())

    def operation_guidance(self):
        return dict(self.gmail.operation_guidance())

    def error_statuses(self):
        return dict(self.gmail.error_statuses())

    def calendar_providers(self):
        return (CalendarProvider("google", self.calendar, connections=self.calendar.connections, sends_invitations=True),)

    def mail_accounts(self):
        """The Gmail accounts for the built-in engine, asked after every engine start; ``()`` while not connected."""
        return self.setup.accounts() if self.setup is not None else ()

    def owner_routes(self):
        return (OwnerRoute("GET", ("root", "extensions", self.id, "file"), owner_route(lambda: self.gmail.operations.outbox)),)

    def assets(self):
        directory = Path(__file__).parent / "assets"
        scripts = tuple(name for name in ("gmail.js",) if (directory / name).is_file())
        return Assets(directory, scripts=scripts) if scripts else None

    def install(self, runtime):
        self.runtime = runtime
        folder = runtime.extension_private(self.id)
        self.calendar.bind(folder)
        self.setup = setup.Setup(folder, setup.RuntimeHost(runtime, self.gmail), engine=self.engine, transport=self._transport,
                                 refresh=self._refresh)
        setup.StartTool(runtime.application, self.setup).register(runtime.registry)
        setup.SetupTool(runtime.application, self.setup).register(runtime.registry)
        self.gmail.register(runtime)
        runtime.contact_times.provide(self.id, partial(newest_mail, GmailClient(self)))

    def setup_handler(self):
        """The contract's set-up handler, once ``install`` has made the lifecycle."""
        return setup.GoogleSetup(self.setup) if self.setup is not None else None

    def _refresh(self):
        """Have Qorqbot read the status of the private files again: the connection a tool just saved or removed makes Google
        ready or not at once. The runtime's set-ups are asked only when something acts on the extension, so this is the one
        way a change made by Ordubashy's tools reaches the status."""
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is not None:
            setups.kept(self.id)


def create(config=None):
    """The declaration. Google takes no configuration: its key is set up by Ordubashy and kept in its private folder. A
    configuration entry left over from an older installation is refused rather than ignored (the carry-over takes it out)."""
    if config:
        raise DomainError("invalid_installation", "The Google extension takes no configuration; its key is set up by Ordubashy")
    return Google()
