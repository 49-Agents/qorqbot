"""The ``fastmail`` extension: the owner's Fastmail mail, set up by Ordubashy with an API token and used through the built-in
email engine, and the Fastmail CalDAV calendar.

Fastmail is a built-in extension under the extension contract (``docs/EXTENSION-CONTRACT.md``): Qorqbot finds its folder at
start, draws its card from the manifest and reads its status from the files of its private folder alone. Being found, loaded
and installed reads no token, contacts nobody and registers nothing but its tools and its one durable program. The owner types
the Fastmail API token on the card, or Ordubashy hands it in with ``extensions_setup``; ``setup.py`` checks it with Fastmail and
keeps it, with the address and account Fastmail named, in the private folder (``store.py``). From then on the extension hands
the account to the built-in email engine (``mail_accounts``), which runs it like a Gmail account; ``client.py`` is how the
twenty ``fastmail_*`` tools (``operations.py`` and ``program.py``) talk to the engine's account routes. New mail is noted by
the engine's own arrival list, so the extension has no arrival source of its own.

Besides its tools the code gives Qorqbot the parts the contract admits (rule 17): the policy rules of the sending tools, their
Global discovery, the Global capability ``manage_fastmail``, the Signoff outcomes of the sends, the owner's reads for the
conversation reader, the error statuses, the assets of the Signoff screen, the mail account for the engine and the ``fastmail``
CalDAV connection type, which keeps its login in the owner's ``calendar.json`` and needs no engine.

Paper's optional sender route is the one thing that does not use the built-in engine: ``route_client()`` gives it the managed
routes of an engine run on its own, named by an optional private file (``external.py``), and nothing else."""

from __future__ import annotations

from functools import partial
from pathlib import Path

import httpx

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError, PolicyDecision

from qorqut.agentic.text import render
from qorqut.extensions import Assets, CalendarProvider, Extension, OwnerRoute, owner_sends_decision
from qorqut.outbound_files.mail import owner_route

from . import external, operations, program, setup
from .calendar import FastmailCalendar
from .client import FastmailClient
from .contacts import newest_mail
from .outcome import email_outcome

ID = "fastmail"
OWNER_READS = ("fastmail_capabilities_get", "fastmail_message_get", "fastmail_thread_get")
# Stable HTTP statuses for this extension's own refusals; unlisted codes keep the host's defaults. Every code starts with
# ``fastmail_``, as the contract asks of the codes of an extension.
STATUSES = {"fastmail_account_mismatch": 409, "fastmail_request_conflict": 409, "fastmail_sender_identity_denied": 403}


def sending_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # A mail in the owner's name is the coordinator's alone to propose: a worker sends him the request.
    refused = owner_sends_decision(role_id)
    if refused is not None:
        return refused
    # Exact-content owner review remains mandatory even with an allow override.
    denied = overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied or scope != "global" else "signoff", "email_owner_approval")


def guidance(agentic_view):
    """The provider guide an instruction layer made while Fastmail was selected holds as its ``fastmail`` source. The layer reads
    this call (``resources/index.json`` names it as the guide's source site) to prove where the text is used; nothing registers it
    as an operation's guidance now, because the plugin skill carries the same guidance for an installation whose layer never held
    that source (``operation_guidance`` below)."""
    return render(agentic_view, "fastmail", "qorqut_fastmail/resources/email-management/providers/fastmail.md")


class Fastmail(Extension):
    id = ID

    def __init__(self, *, engine=None, transport=None, host_factory=setup.RuntimeHost, client_factory=httpx.Client):
        # Python-only test seams, read at ``install`` and at a call; a start passes none.
        self._engine, self._transport, self.host_factory = engine, transport, host_factory
        self._client_factory = client_factory
        self._client = None
        self.runtime = self.operations = self.program = self.handler = None

    # -- what the tools may ask of this extension --------------------------------------------------------------------
    def connection(self) -> dict | None:
        """The public connection record plus ``account_id`` (the engine's id of the account); None when not connected."""
        return self.handler.connection() if self.handler is not None else None

    def engine(self):
        """The built-in email engine's client."""
        if self._engine is not None:
            return self._engine
        if self.runtime is None:
            raise DomainError("operation_unavailable", "The mail engine is not available")
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def client(self) -> FastmailClient:
        """The engine's routes for the connected account, built on first use; nothing is contacted until a call needs it."""
        if self._client is None:
            self._client = FastmailClient(self)
        return self._client

    def route_client(self):
        """Paper's managed sender routes (``route_change`` and ``routes``) on an email engine run on its own, or None. It is
        None unless the private file ``external-engine.json`` names such an engine; it is read now, not when the extension is
        found or installed, and nothing of it is contacted until Paper makes a request."""
        if self.runtime is None:
            return None
        try:
            config = external.load(self.runtime.extension_private(ID))
        except DomainError:
            return None
        return external.RouteClient(config, client_factory=self._client_factory) if config is not None else None

    # -- declarations ------------------------------------------------------------------------------------------------
    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def calendar_providers(self):
        # None, not False: a Fastmail calendar may be synced with Google, which emails guests, and Fastmail's own
        # calendars schedule by email; the CalDAV reply does not say which happened.
        return (CalendarProvider("fastmail", FastmailCalendar, sends_invitations=None),)

    def mail_accounts(self):
        """The Fastmail account for the built-in engine, asked after every engine start; ``()`` while not connected."""
        return self.handler.accounts() if self.handler is not None else ()

    def global_capabilities(self):
        return (operations.CAPABILITY,)

    def policy_rules(self):
        return {name: sending_policy for name in operations.SENDING}

    def global_discovery_operations(self):
        return tuple(operations.SENDING)

    def signoff_outcomes(self):
        return {name: email_outcome for name in operations.SENDING}

    def operation_guidance(self):
        return {}      # the plugin skill carries the guidance; a layer made without the old Fastmail source has none to render

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("fastmail.js",), styles=("fastmail.css",))

    def owner_routes(self):
        return (*(OwnerRoute("POST", ("root", "extensions", ID, "operations", name), owner_read_route(name))
                  for name in OWNER_READS),
                OwnerRoute("GET", ("root", "extensions", ID, "file"), owner_route(lambda: self.operations.outbox)))

    def error_statuses(self):
        return dict(STATUSES)

    # -- runtime wiring ----------------------------------------------------------------------------------------------
    def install(self, runtime):
        self.runtime = runtime
        self.handler = setup.FastmailSetup(runtime.extension_private(ID), setup.FIELDS, host=self.host_factory(runtime),
                                           transport=self._transport)
        self.operations = operations.FastmailOperations(runtime, self)
        self.operations.register(runtime.registry)
        self.program = program.register(runtime.programs, self)
        runtime.application.fastmail = self.operations      # the durable program rechecks authority through this
        runtime.contact_times.provide(ID, partial(newest_mail, self.client()))

    def setup_handler(self):
        return self.handler


def owner_read_route(name):
    """Exactly the optional conversation reader's Global reads, behind the host's owner/origin checks."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        context, _ = api.context(actor)
        args, options = split_options(await read_json(request))
        if (options.project_id is not None or options.review_project_id is not None
                or args.pop("scope", "global") != "global"):
            raise DomainError("forbidden", "Fastmail reads are Global and cannot select a project")
        result = await anyio.to_thread.run_sync(lambda: api.runtime.application.invoke(context, name, args, options))
        return response(result, statuses=api.statuses)
    return handle


def create(config=None):
    """The declaration. Fastmail takes no configuration: its token is set up by Ordubashy and kept in its private folder, and
    the engine it talks to is the built-in one. A configuration entry left over from an older installation is refused rather
    than ignored (the carry-over takes it out)."""
    if config:
        raise DomainError("invalid_installation", "The Fastmail extension takes no configuration; its token is set up by Ordubashy")
    return Fastmail()
