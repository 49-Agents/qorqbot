from pathlib import Path

from qorqut.extensions import Extension, OwnerRoute, ServiceDeclaration
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError, PolicyDecision
from qorqut_operations.global_agents import global_agent_ids

from . import store
from .notifications import OwnerNotifications

ENTRIES = tuple(CatalogEntry("telegram_" + name, False, effect, frozenset(exposure), *owner_only) for name, effect, exposure, *owner_only in (
    ("send", "records", ("mcp",)),
    ("send_file", "records", ("mcp",)),
    ("history", "read", ("mcp",)),
    ("delivery_get", "read", ("mcp", "dashboard")),
    ("notify", "records", ("dashboard", "worker")),
    ("status", "read", ("dashboard",), True),
    ("delivery_resolve", "records", ("dashboard",), True),
    ("setup", "records", ("mcp",))))


def guidance(*, agentic_view):
    """The host finds the one ``render`` call of this file by reading its text."""
    from qorqut.agentic.text import render
    return render(agentic_view, "telegram", "qorqut_telegram/guidance.md")


def _setup_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Asks the role alone: a rule that looked at ``scope`` would hide the tool at discovery. None leaves the owner's override."""
    return None if role_id == "ordubashy" else PolicyDecision("deny", "telegram_setup_ordubashy_only")


def _agent_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if role_id != "ordubashy":
        return PolicyDecision("deny", "telegram_role")
    if name in overrides:
        return PolicyDecision(overrides[name], "agent_override")
    return PolicyDecision(defaults.get(name, "deny"), "role_default")


def _worker_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """A registered worker carries no role."""
    return PolicyDecision(defaults.get(name, "deny") if role_id is None else "deny", "telegram_worker")


def _owner_route(name):
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        ctx, _ = api.context(actor)
        args, options = split_options(await read_json(request))
        if options.project_id is not None:
            raise DomainError("forbidden", "Telegram owner operations cannot select a project")
        invoke = api.runtime.application.invoke
        return response(await anyio.to_thread.run_sync(lambda: invoke(ctx, name, args, options)))
    return OwnerRoute("POST", ("root", "extensions", "telegram", name), handle)


class Telegram(Extension):
    id = "telegram"
    # What ``reply_notifications`` reads, the last two through ``global_agent_ids``.
    reply_notification_tables = frozenset({"telegram_messages", "agent_profiles", "principals"})

    def __init__(self):
        self.runtime = self.bridge = self.operations = self.setup = self.setup_tool = self.handler = None
        self.notifications = OwnerNotifications(self)

    def tables(self):
        from .tables import contribution
        return (contribution(),)

    def catalog(self):
        return (CatalogContribution(self.id, entries=ENTRIES),)

    def policy_rules(self):
        agent = ("telegram_send", "telegram_send_file", "telegram_history", "telegram_delivery_get")
        return {**dict.fromkeys(agent, _agent_rule), "telegram_notify": _worker_rule, "telegram_setup": _setup_rule}

    def operation_guidance(self):
        return {"telegram_send": lambda view: guidance(agentic_view=view)}

    def owner_input_sources(self):
        from . import evidence_source
        return {self.id: evidence_source}

    def owner_notifications(self):
        return self.notifications

    def reply_notifications(self, uow):
        agents = global_agent_ids(uow.connection)
        rows = store.query(uow, "SELECT * FROM telegram_messages WHERE direction='outbound' AND purpose='reply' AND sensitive=0 "
                           f"AND body_redacted=0 AND agent_id IN ({','.join('?' * len(agents))}) ORDER BY created_at DESC LIMIT 30", *agents)
        return [{"id": "telegram:" + row["id"], "kind": "global", "agent_id": row["agent_id"], "agent_name": row["chat_name"],
                 "text": (row["body"] or "")[:180], "body": row["body"], "created_at": row["created_at"]} for row in rows]

    def install(self, runtime):
        """Reads no file and starts nothing. The private files are in the extension's own folder; spool, media and lock stay in
        the instance's."""
        from . import setup
        from .bridge import TelegramBridge
        from .operations import TelegramOperations
        self.runtime, folder = runtime, runtime.extension_private(self.id)
        self.bridge = TelegramBridge(runtime, config_path=Path(folder.path) / setup.CONFIG_FILE, authority_check=runtime.require_authority,
                                     state_dir=Path(runtime.paths.instance_root) / "extensions" / self.id)
        self.bridge.token_changed = lambda: setup.refresh_card(runtime)
        self.operations = TelegramOperations(runtime, self.bridge).register()
        self.bridge.admit_hooks["reminder_occurrence"] = self.notifications.admit
        self.setup = setup.Setup(folder, self.bridge, setup.RuntimeHost(runtime))
        self.setup_tool = setup.SetUpTool(runtime.application, self.setup).register(runtime.registry)
        self.handler = setup.Handler(self.setup)

    def services(self):
        if self.setup is None:
            return ()
        place = "broadcast_dispatcher"
        return (ServiceDeclaration(self.id, self.setup, start_before=place, stop_before=place, timeout=35),)

    def setup_handler(self):
        return self.handler

    def owner_routes(self):
        return tuple(map(_owner_route, ("telegram_status", "telegram_delivery_get", "telegram_delivery_resolve", "telegram_notify")))


def create(config=None):
    if config not in (None, {}):
        raise DomainError("invalid_installation",
                          "Telegram extension takes an empty configuration; its private binding is configured separately")
    return Telegram()
