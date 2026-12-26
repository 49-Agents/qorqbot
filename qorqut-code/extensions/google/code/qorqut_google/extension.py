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
    signoff_outcome_tables = frozenset({"jobs"})  # all the send-status callback reads

    def __init__(self, *, engine=None, transport=None):
        self.runtime = self.setup = None
        self._engine, self._transport = engine, transport
        self.gmail = Gmail(self)
        self.calendar = Calendar()

    def connections(self) -> tuple:
        return self.setup.connections() if self.setup is not None else ()

    def connection(self) -> dict | None:
        return next(iter(self.connections()), None)

    def engine(self):
        if self._engine is not None:
            return self._engine
        if self.runtime is None:
            raise DomainError("operation_unavailable", "The mail engine is not available")
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def agent_id(self) -> str | None:
        connection = self.connection()
        return connection["agent_id"] if connection else None

    def catalog(self):
        # The host refuses two contributions of one owner.
        own = (CatalogEntry(text.START_TOOL, True, "records", MCP), CatalogEntry(text.SETUP_TOOL, False, "records", MCP))
        return (CatalogContribution(self.id, entries=(*own, *self.gmail.catalog_entries())),)

    def policy_rules(self):
        return {text.START_TOOL: setup.start_policy, text.SETUP_TOOL: setup.setup_policy, **self.gmail.policy_rules()}

    def global_discovery_operations(self):
        return (text.START_TOOL, *self.gmail.global_discovery_operations())

    def global_capabilities(self):
        return tuple(self.gmail.global_capabilities())

    # The held-mail check reads no table.
    private_signoff_tables = frozenset()

    def private_signoffs(self):
        return dict(self.gmail.private_signoffs())

    def signoff_outcomes(self):
        return dict(self.gmail.signoff_outcomes())

    def operation_guidance(self):
        return dict(self.gmail.operation_guidance())

    def error_statuses(self):
        return dict(self.gmail.error_statuses())

    def calendar_providers(self):
        return (CalendarProvider(ID, self.calendar, connections=self.calendar.connections, sends_invitations=True),)

    def mail_accounts(self):
        return self.setup.accounts() if self.setup is not None else ()

    def owner_routes(self):
        return (OwnerRoute("GET", ("root", "extensions", self.id, "file"), owner_route(lambda: self.gmail.operations.outbox)),)

    def assets(self):
        directory = Path(__file__).parent / "assets"
        return Assets(directory, scripts=("gmail.js",)) if (directory / "gmail.js").is_file() else None

    def install(self, runtime):
        self.runtime = runtime
        folder = runtime.extension_private(self.id)
        self.calendar.bind(folder)
        self.setup = setup.Setup(folder, setup.RuntimeHost(runtime, self.gmail), engine=self.engine,
                                 transport=self._transport, refresh=self._refresh)
        setup.StartTool(runtime.application, self.setup).register(runtime.registry)
        setup.SetupTool(runtime.application, self.setup).register(runtime.registry)
        self.gmail.register(runtime)
        runtime.contact_times.provide(self.id, partial(newest_mail, GmailClient(self)))

    def setup_handler(self):
        return setup.GoogleSetup(self.setup) if self.setup is not None else None

    def _refresh(self):
        # The host asks its set-ups only when something acts on the extension.
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is not None:
            setups.kept(self.id)


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "The Google extension takes no configuration; its key is set up by Ordubashy")
    return Google()
