from __future__ import annotations

from functools import partial
from pathlib import Path

from qorqut.extensions import Assets, Extension, OwnerRoute
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, OperationResult, PolicyDecision

from . import ID, MEDIA, READ, SEND


def send_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "imessage_owner_approval")


def read_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    return None if role_id == "ordubashy" else PolicyDecision("deny", "imessage_ordubashy_only")


def _privacy_route(extension):
    """The owner's ``{"action": "list"|"set", ...}``; the transport runs it for the owner only."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        from . import privacy
        args, options = split_options(await read_json(request, limit=65536))
        if options.project_id is not None:
            raise DomainError("forbidden", "iMessage chat privacy cannot select a project")

        def run():
            action = args.get("action")
            if action == "list":
                return privacy.listing(extension.operations, args.get("query", ""), args.get("after_chat", ""))
            if action == "set":
                return privacy.change(extension.operations, args.get("chat_id"), args.get("mode"))
            raise DomainError("validation_error", "action must be list or set")

        return response(OperationResult.ok(await anyio.to_thread.run_sync(run), request_id=request_id))
    return handle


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

    private_signoff_tables = frozenset({"agent_profiles", "principals"})

    def private_signoffs(self):
        return {SEND: self.visible}

    def visible(self, context, uow):
        return bool(self.operations is not None and context.principal_kind == "agent"
                    and self.operations.bound_agent(uow) == context.principal_id)

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("imessage.js",), styles=("imessage.css",))

    def owner_routes(self):
        return (OwnerRoute("POST", ("root", "extensions", ID, "privacy"), _privacy_route(self)),)

    def install(self, runtime):
        # These need qorqut_whatsapp, on the import path only once every extension is loaded.
        from . import contacts, media, setup
        from .operations import IMessageOperations
        from .program import register_program
        self.operations = IMessageOperations(runtime.application, runtime.paths, runtime.programs)
        self.operations.register(runtime.registry)
        self.program = register_program(runtime.programs, self.operations)
        media.IMessageMediaOperations(runtime, self.operations).register(runtime.registry)
        runtime.contact_times.provide(ID, partial(contacts.read, self.operations))
        self.handler = setup.Setup(self.operations, setup.RuntimeHost(runtime))

    def setup_handler(self):
        return self.handler


def create(config=None):
    if config:
        raise DomainError("invalid_installation", "iMessage takes no configuration")
    return IMessage()
