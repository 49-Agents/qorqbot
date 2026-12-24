"""The WhatsApp extension: ``qorqut_whatsapp.extension:create``.

WhatsApp follows the extension contract (``docs/EXTENSION-CONTRACT.md``): it is one built-in folder with a manifest, a
plugin part and ``code/``, set up by pairing. The owner links the phone from the WhatsApp card in Settings > Connections
(or Ordubashy starts it with ``extensions_setup``) and scans the code the card shows; ``setup.py`` holds that lifecycle.

It gives Qorqbot its four tools (``whatsapp_read``, ``whatsapp_media``, which opens one received file, and the
owner-approved ``whatsapp_send`` and ``whatsapp_send_file``), its install, its set-up handler, its receiver service, when a
person's chat last had a message (``contacts.py``), and the parts that keep sending private and approved: the policy
rules, the Signoff visibility, the Signoff card. The factory and
``install`` read no file, start nothing and contact nothing; the receiver runs only while WhatsApp is ready and in effect
for an agent.
"""
from functools import partial
from pathlib import Path

from qorqut.agentic.text import render
from qorqut.extensions import Assets, Extension, OwnerRoute, ServiceDeclaration
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.application.plans import schema
from qorqut_operations.background.programs import Program
from qorqut_operations.contracts import DomainError, OperationResult, PolicyDecision

from . import contacts, file_operations, media, media_send, privacy, setup
from .file_operations import WhatsAppFileOperations
from .operations import WhatsAppSendOperations, OPERATION, PROGRAM, READ
from .program import WhatsAppSendProgram


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """The one owner-approval rule of both sends, decided before any override.

    Sending a file carries the same authority as sending a message, so the file tool follows the message tool's decision
    when the profile holds none of its own: it may be denied on its own in the agent's settings, and otherwise it is
    granted exactly when ``whatsapp_send`` is. A result of *Signoff* still only comes for the Global Ordubashy."""
    if name == file_operations.OPERATION:
        granted = overrides.get(name, overrides.get(OPERATION, defaults.get(OPERATION, "deny"))) != "deny"
    else:
        granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "whatsapp_owner_approval")


def read_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Before any override: reading is Ordubashy's; for him the ordinary policy decides. The handler still proves the exact
    bound agent."""
    return None if role_id == "ordubashy" else PolicyDecision("deny", "whatsapp_read_ordubashy_only")


FILE_SCHEMA = schema({
    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$", "minLength": 64, "maxLength": 64},
    "name": {"type": "string", "minLength": 1, "maxLength": 255},
    "kind": {"enum": list(media_send.KINDS)},
    "mime": {"type": "string", "minLength": 1, "maxLength": 255},
    "size": {"type": "integer", "minimum": 1, "maximum": 2 * 1024 * 1024 * 1024}},
    ("sha256", "name", "kind", "mime", "size"))
TEXT_JOB = schema({
    "scope": {"const": "global"}, "account_ref": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "chat_id": {"type": "string", "minLength": 3, "maxLength": 160},
    "text": {"type": "string", "minLength": 1, "maxLength": 16384}},
    ("scope", "account_ref", "chat_id", "text"))
FILE_JOB = schema({
    "scope": {"const": "global"}, "account_ref": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "chat_id": {"type": "string", "minLength": 3, "maxLength": 160},
    "file": FILE_SCHEMA, "caption": {"type": "string", "maxLength": media_send.CAPTION_MAX}},
    ("scope", "account_ref", "chat_id", "file", "caption"))
# The one program runs both jobs the owner's two WhatsApp Signoffs queue: one text message, or one file.
JOB_SCHEMA = {"oneOf": [TEXT_JOB, FILE_JOB]}


def register_program(programs, operations):
    program = WhatsAppSendProgram(operations)
    programs.register(Program(PROGRAM, 1, JOB_SCHEMA, program.run, {}, (), (), scope_kinds=("global",),
        external=True, recover=program.recover, timeout_seconds=300, routine_allowed=False, background_queue="whatsapp"))
    return program


def guidance(*, agentic_view):
    """The agent text the instruction layer's inventory reads from this file (``index.json``, ``source_site``): the
    layer finds the one ``render`` call here to import the guidance. Nothing in the extension calls it any more."""
    return "\n" + render(agentic_view, "whatsapp", "qorqut_whatsapp/guidance.md") + "\n"


class WhatsApp(Extension):
    id = "whatsapp"

    def __init__(self):
        self.paths = None
        self.operations = self.files = self.media = self.receiver = self.setup = self.handler = None

    def catalog(self):
        return (CatalogContribution(self.id, entries=(CatalogEntry(OPERATION, True, "compound", frozenset({"mcp"}), proof=True),
                                                      CatalogEntry(file_operations.OPERATION, True, "compound",
                                                                   frozenset({"mcp"}), proof=True),
                                                      CatalogEntry(READ, False, "read", frozenset({"mcp"})),
                                                      CatalogEntry(media.OPERATION, False, "read", frozenset({"mcp"})))),)

    def policy_rules(self):
        # Both owner-approved sends take the same rule: only the role is checked here, so a discovery evaluation in either
        # scope can still list the tool for Ordubashy.
        return {OPERATION: policy, file_operations.OPERATION: policy, READ: read_policy, media.OPERATION: media.policy}

    def global_discovery_operations(self):
        return (OPERATION, file_operations.OPERATION)

    def private_signoffs(self):
        return {OPERATION: self.visible, file_operations.OPERATION: self.visible}

    def visible(self, context, uow):
        return bool(self.operations is not None and context.principal_kind == "agent"
                    and self.operations.bound_agent(uow) == context.principal_id)

    def assets(self):
        return Assets(Path(__file__).parent / "assets", scripts=("whatsapp.js",), styles=("whatsapp.css",))

    def owner_routes(self):
        """The owner's chat privacy page: the one place the hidden and send-only rules are read or changed. It is not a
        catalog entry, a policy rule, a guidance line or a tool, so no agent can list, read or change them."""
        return (OwnerRoute("POST", ("root", "extensions", self.id, "privacy"), privacy_route(self)),)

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
        # The receiver is a child of this one service step, which the host runs only while WhatsApp is ready and in effect.
        return (ServiceDeclaration("whatsapp_receiver", self.setup, start_before="background", stop_before="background",
            running=lambda service: service.running()),)


def privacy_route(extension):
    """The owner's chat privacy actions, ``{"action": "list"|"set", ...}``, answered with the rule list and one page of
    the helper's chats (``privacy.list``/``privacy.set``).

    The transport runs an extension owner route only for the human installation owner, after the owner cookie, the same
    origin and the authority check; the body can select no project. The work runs in a worker thread, never on the event
    loop."""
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
