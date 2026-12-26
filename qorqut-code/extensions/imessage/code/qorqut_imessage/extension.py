"""The iMessage extension: ``qorqut_imessage.extension:create``.

One built-in folder under the extension contract (``docs/EXTENSION-CONTRACT.md``), only for a Mac. It gives the owner's
Ordubashy ``imessage_read``, ``imessage_media`` and the owner-approved ``imessage_send``, and shares WhatsApp's reading,
privacy, file and set-up code (``requires.extensions``). Those modules are imported in ``install``, when the code of every
extension is on the import path. The factory and ``install`` read no message, start nothing and ask macOS for nothing."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from qorqut.extensions import Assets, Extension, OwnerRoute
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, OperationResult, PolicyDecision

from . import ID, MEDIA, READ, SEND


def send_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Always the owner's Signoff, for the Global Ordubashy alone, and only once the owner's grant is there."""
    granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "imessage_owner_approval")


def read_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Reading is Ordubashy's; for him the ordinary policy decides, and the handler still proves the exact agent."""
    return None if role_id == "ordubashy" else PolicyDecision("deny", "imessage_ordubashy_only")


class IMessage(Extension):
    id = ID

    def __init__(self):
        self.operations = self.program = self.handler = None

    def catalog(self):
        mcp = frozenset({"mcp"})
        return (CatalogContribution(ID, entries=(
            CatalogEntry(SEND, True, "compound", mcp, proof=True), CatalogEntry(READ, False, "read", mcp),
            CatalogEntry(MEDIA, False, "read", mcp))),)

    def policy_rules(self):
        return {SEND: send_policy, READ: read_policy, MEDIA: read_policy}

    def global_discovery_operations(self):
        return (SEND,)

    def private_signoffs(self):
        return {SEND: self.visible}

    def visible(self, context, uow):
        return bool(self.operations is not None and context.principal_kind == "agent"
                    and self.operations.bound_agent(uow) == context.principal_id)

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("imessage.js",), styles=("imessage.css",))

    def owner_routes(self):
        return (OwnerRoute("POST", ("root", "extensions", ID, "privacy"), privacy_route(self)),)

    def install(self, runtime):
        from . import contacts, media, setup
        from .operations import IMessageOperations
        from .program import register_program
        self.operations = IMessageOperations(runtime.application, runtime.paths, runtime.programs).register(runtime.registry)
        self.program = register_program(runtime.programs, self.operations)
        media.IMessageMediaOperations(runtime, self.operations).register(runtime.registry)
        runtime.contact_times.provide(ID, partial(contacts.read, self.operations))
        self.handler = setup.Setup(self.operations, setup.RuntimeHost(runtime))

    def setup_handler(self):
        return self.handler


def privacy_route(extension):
    """The owner's chat privacy actions, ``{"action": "list"|"set", ...}``; the transport runs it for the owner only."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        from . import privacy
        args, options = split_options(await read_json(request, limit=65536))
        if options.project_id is not None:
            raise DomainError("forbidden", "iMessage chat privacy cannot select a project")

        def run():
            if args.get("action") == "list":
                return privacy.listing(extension.operations, args.get("query", ""), args.get("after_chat", ""))
            if args.get("action") == "set":
                return privacy.change(extension.operations, args.get("chat_id"), args.get("mode"))
            raise DomainError("validation_error", "action must be list or set")

        return response(OperationResult.ok(await anyio.to_thread.run_sync(run), request_id=request_id))
    return handle


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "iMessage takes no configuration")
    return IMessage()
