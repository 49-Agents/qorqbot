from functools import partial
from pathlib import Path

from qorqut.agentic.text import render
from qorqut.extensions import Assets, Extension, OwnerRoute, ServiceDeclaration
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.background.programs import Program
from qorqut_operations.contracts import DomainError, OperationResult, PolicyDecision

from . import contacts, file_operations, media, media_send, privacy, setup
from .file_operations import WhatsAppFileOperations
from .operations import OPERATION, PROGRAM, READ, WhatsAppSendOperations
from .program import WhatsAppSendProgram

SENDS = (OPERATION, file_operations.OPERATION)


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """A file send without a decision of its own follows whatsapp_send's."""
    inherited = defaults.get(name, "deny")
    if name == file_operations.OPERATION:
        inherited = overrides.get(OPERATION, defaults.get(OPERATION, "deny"))
    granted = overrides.get(name, inherited) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "whatsapp_owner_approval")


def read_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    return None if role_id == "ordubashy" else PolicyDecision("deny", "whatsapp_read_ordubashy_only")


def _string(**limits):
    return {"type": "string", **limits}


def _job(**fields):
    fields = {"scope": {"const": "global"}, "account_ref": _string(pattern="^[a-f0-9]{64}$"),
              "chat_id": _string(minLength=3, maxLength=160), **fields}
    return schema(fields, tuple(fields))


_FILE = {
    "sha256": _string(pattern="^[0-9a-f]{64}$", minLength=64, maxLength=64),
    "name": _string(minLength=1, maxLength=255),
    "kind": {"enum": list(media_send.KINDS)},
    "mime": _string(minLength=1, maxLength=255),
    "size": {"type": "integer", "minimum": 1, "maximum": 2 * 1024 * 1024 * 1024}}
JOB_SCHEMA = {"oneOf": [
    _job(text=_string(minLength=1, maxLength=16384)),
    _job(file=schema(_FILE, tuple(_FILE)), caption=_string(maxLength=media_send.CAPTION_MAX))]}


def register_program(programs, operations):
    program = WhatsAppSendProgram(operations)
    programs.register(Program(PROGRAM, 1, JOB_SCHEMA, program.run, {}, (), (), scope_kinds=("global",),
        external=True, recover=program.recover, timeout_seconds=300, routine_allowed=False, background_queue="whatsapp"))
    return program


def guidance(*, agentic_view):
    """Read with ast by the product's instruction inventory; nothing here calls it."""
    return "\n" + render(agentic_view, "whatsapp", "qorqut_whatsapp/guidance.md") + "\n"


class WhatsApp(Extension):
    id = "whatsapp"

    def __init__(self):
        self.paths = None
        self.operations = self.files = self.media = self.receiver = self.setup = self.handler = None

    def catalog(self):
        mcp = frozenset({"mcp"})
        entries = (*(CatalogEntry(name, True, "compound", mcp, proof=True) for name in SENDS),
                   *(CatalogEntry(name, False, "read", mcp) for name in (READ, media.OPERATION)))
        return (CatalogContribution(self.id, entries=entries),)

    def policy_rules(self):
        return {**dict.fromkeys(SENDS, policy), READ: read_policy, media.OPERATION: media.policy}

    def global_discovery_operations(self):
        return SENDS

    private_signoff_tables = frozenset({"agent_profiles", "principals"})

    def private_signoffs(self):
        return dict.fromkeys(SENDS, self.visible)

    def visible(self, context, uow):
        return bool(self.operations is not None and context.principal_kind == "agent"
                    and self.operations.bound_agent(uow) == context.principal_id)

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("whatsapp.js",), styles=("whatsapp.css",))

    def owner_routes(self):
        """The only way to read or change the privacy rules; deliberately no tool or catalog entry."""
        return (OwnerRoute("POST", ("root", "extensions", self.id, "privacy"), _privacy_route(self)),)

    def install(self, runtime):
        self.paths = runtime.paths
        self.operations = WhatsAppSendOperations(
            runtime.application, runtime.paths, runtime.programs,
            domains=getattr(runtime, "domains", None)).register(runtime.registry)
        register_program(runtime.programs, self.operations)
        self.files = WhatsAppFileOperations(self.operations).register(runtime.registry)
        self.media = media.WhatsAppMediaOperations(runtime).register(runtime.registry)
        runtime.contact_times.provide(self.id, partial(contacts.read, self.operations))
        from .receiver import Receiver
        self.receiver = Receiver(runtime.paths)
        self.setup = setup.Setup(runtime.paths, self.receiver, setup.RuntimeHost(runtime))
        self.handler = setup.Handler(self.setup)

    def setup_handler(self):
        return self.handler

    def services(self):
        if self.setup is None:
            return ()
        return (ServiceDeclaration("whatsapp_receiver", self.setup, start_before="background", stop_before="background",
            running=lambda service: service.running()),)


def _privacy_route(extension):
    """The host runs it for the human owner only, after its cookie, origin and authority checks."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        args, options = split_options(await read_json(request, limit=65536))
        if options.project_id is not None:
            raise DomainError("forbidden", "WhatsApp chat privacy cannot select a project")

        def run():
            action = args.get("action")
            if action == "list":
                return privacy.list(api.runtime.paths, args.get("query", ""), args.get("after_chat", ""))
            if action == "set":
                return privacy.set(api.runtime.paths, extension.receiver, args.get("chat_id"), args.get("mode"))
            raise DomainError("validation_error", "action must be list or set")

        return response(OperationResult.ok(await anyio.to_thread.run_sync(run), request_id=request_id))
    return handle


def create(config=None):
    if config is not None and (not isinstance(config, dict) or config):
        raise DomainError("invalid_installation", "WhatsApp extension takes an empty configuration; its private binding is configured separately")
    return WhatsApp()
