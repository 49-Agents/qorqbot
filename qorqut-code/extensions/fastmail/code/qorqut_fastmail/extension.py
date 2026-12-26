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
STATUSES = {"fastmail_account_mismatch": 409, "fastmail_request_conflict": 409, "fastmail_sender_identity_denied": 403}


def sending_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if (refused := owner_sends_decision(role_id)) is not None:
        return refused
    # An allow override never removes the owner's review.
    denied = overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied or scope != "global" else "signoff", "email_owner_approval")


def guidance(agentic_view):
    return render(agentic_view, "fastmail", "qorqut_fastmail/resources/email-management/providers/fastmail.md")


class Fastmail(Extension):
    id = ID

    def __init__(self, *, engine=None, transport=None, host_factory=setup.RuntimeHost, client_factory=httpx.Client):
        self._engine, self._transport, self.host_factory = engine, transport, host_factory
        self._client_factory, self._client = client_factory, None
        self.runtime = self.operations = self.program = self.handler = None

    def connection(self):
        return None if self.handler is None else self.handler.connection()

    def engine(self):
        if self._engine is not None:
            return self._engine
        if self.runtime is None:
            raise DomainError("operation_unavailable", "The mail engine is not available")
        return setup.RuntimeHost(self.runtime).engine()

    def client(self):
        if self._client is None:
            self._client = FastmailClient(self)
        return self._client

    def route_client(self):
        if self.runtime is None:
            return None
        try:
            config = external.load(self.runtime.extension_private(ID))
        except DomainError:
            return None
        return None if config is None else external.RouteClient(config, client_factory=self._client_factory)

    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def calendar_providers(self):
        # None: the CalDAV reply does not say whether guests were emailed.
        return (CalendarProvider("fastmail", FastmailCalendar, sends_invitations=None),)

    def mail_accounts(self):
        return () if self.handler is None else self.handler.accounts()

    def global_capabilities(self):
        return (operations.CAPABILITY,)

    def policy_rules(self):
        return dict.fromkeys(operations.SENDING, sending_policy)

    def global_discovery_operations(self):
        return tuple(operations.SENDING)

    def signoff_outcomes(self):
        return dict.fromkeys(operations.SENDING, email_outcome)

    def operation_guidance(self):
        return {}

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("fastmail.js",), styles=("fastmail.css",))

    def owner_routes(self):
        return (*(OwnerRoute("POST", ("root", "extensions", ID, "operations", name), owner_read_route(name))
                  for name in OWNER_READS),
                OwnerRoute("GET", ("root", "extensions", ID, "file"), owner_route(lambda: self.operations.outbox)))

    def error_statuses(self):
        return dict(STATUSES)

    def install(self, runtime):
        self.runtime = runtime
        self.handler = setup.FastmailSetup(runtime.extension_private(ID), setup.FIELDS, host=self.host_factory(runtime),
                                           transport=self._transport)
        self.operations = operations.FastmailOperations(runtime, self)
        self.operations.register(runtime.registry)
        self.program = program.register(runtime.programs, self)
        runtime.application.fastmail = self.operations      # the program rechecks authority through this
        runtime.contact_times.provide(ID, partial(newest_mail, self.client()))

    def setup_handler(self):
        return self.handler


def owner_read_route(name):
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
    if config:
        raise DomainError("invalid_installation", "The Fastmail extension takes no configuration; its token is set up by Ordubashy")
    return Fastmail()
