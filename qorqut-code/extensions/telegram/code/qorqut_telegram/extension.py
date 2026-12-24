"""The Telegram extension: ``qorqut_telegram.extension:create``.

Telegram follows the extension contract (``docs/EXTENSION-CONTRACT.md``): it is one built-in folder with a manifest, a
plugin part and ``code/``, set up by pairing. Ordubashy makes the bot with @BotFather and hands the token in with
``telegram_setup`` (or the owner pastes it on the card); the owner then opens the link the card shows and presses Start in
Telegram. ``setup.py`` holds that whole life of it.

It gives Qorqbot its tools (``telegram_send``, ``telegram_send_file``, ``telegram_history``, ``telegram_delivery_get``,
``telegram_notify``, and the owner's own status and receipt routes), its ``telegram_setup`` tool, its install, its set-up
handler, its one service (the bridge: poller, spool, Signoff posts, cleanup and the program gateway), and the parts that
keep the owner's messages, reminders, reply cards and history working. The factory and ``install`` read no file, start
nothing and contact nothing; the bridge runs only while Telegram is ready and in effect for an agent.
"""
from pathlib import Path

from qorqut.extensions import Extension, OwnerRoute, ServiceDeclaration
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError

from .catalog import ENTRIES
from .notifications import OwnerNotifications
from .policy import rule, setup_rule, TELEGRAM_AGENT_OPERATIONS


def guidance(*, agentic_view):
    """The agent text the instruction layer's inventory reads from this file (``index.json``, ``source_site``): the layer
    finds the one ``render`` call here to import the guidance that ``operation_guidance`` serves for ``telegram_send``."""
    from qorqut.agentic.text import render
    return render(agentic_view, "telegram", "qorqut_telegram/guidance.md")


class Telegram(Extension):
    id = 'telegram'

    def __init__(self):
        self.runtime = self.bridge = self.operations = self.setup = self.setup_tool = self.handler = None
        self.notifications = OwnerNotifications(self)

    def tables(self):
        """The extension's own nine tables, contract-clean (``qorqut_telegram.tables``), made at a start like any other
        extension's. A store made while Telegram was a host extension keeps them as frozen storage until the offline
        adoption (``python -m qorqut.migration.telegram_tables``) records them.

        The tables are recorded extension tables, which the store's record already classifies and keeps out of the history
        export (``qorqut.composition.extension_tables.history``), and before the adoption Telegram's frozen storage gives
        that classification (``qorqut.composition.retired_storage``). Telegram therefore declares no ``history()``: its
        own classification would name the same nine tables a second time, which the history composition refuses."""
        from .tables import contribution
        return (contribution(),)

    def catalog(self):
        return (CatalogContribution(self.id, entries=ENTRIES),)

    def policy_rules(self):
        return {name: rule for name in (*TELEGRAM_AGENT_OPERATIONS, 'telegram_notify')} | {'telegram_setup': setup_rule}

    def operation_guidance(self):
        return {"telegram_send": lambda view: guidance(agentic_view=view)}

    def owner_input_sources(self):
        from . import evidence_source
        return {'telegram': evidence_source}

    def owner_notifications(self):
        return self.notifications

    # The reply hook reads its messages and, to know which agents are current globals, their profiles and principals.
    reply_notification_tables = frozenset({'telegram_messages', 'agent_profiles', 'principals'})

    def reply_notifications(self, uow):
        from .reply_notifications import replies
        return replies(uow)

    def install(self, runtime):
        from . import setup as setup_module
        from .bridge import TelegramBridge
        from .legacy_reminders import legacy_admit
        from .operations import TelegramOperations
        self.runtime = runtime
        # Everything private is in the extension's own folder; the spool, the outbound media and the poller lock stay in
        # the instance's extension folder they always used.
        folder = runtime.extension_private(self.id)
        self.bridge = TelegramBridge(runtime, authority_check=runtime.require_authority,
            config_path=Path(folder.path) / setup_module.CONFIG_FILE,
            state_dir=Path(runtime.paths.instance_root) / 'extensions' / self.id)
        self.operations = TelegramOperations(runtime, self.bridge).register()
        self.setup = setup_module.Setup(folder, self.bridge, setup_module.RuntimeHost(runtime))
        self.setup_tool = setup_module.SetUpTool(runtime.application, self.setup).register(runtime.registry)
        self.handler = setup_module.Handler(self.setup)
        self.bridge.admit_hooks['reminder_occurrence'] = self.notifications.admit
        self.bridge.admit_hooks['owner_reminder'] = lambda uow, row: legacy_admit(runtime.reminders.legacy, uow, row)

    def services(self):
        if self.setup is None:
            return ()
        # The bridge is a child of this one service step, which the host runs only while Telegram is ready and in effect.
        return (ServiceDeclaration('telegram', self.setup, start_before='broadcast_dispatcher',
                                   stop_before='broadcast_dispatcher', timeout=35),)

    def setup_handler(self):
        return self.handler

    def owner_routes(self):
        return tuple(OwnerRoute('POST', ('root', 'extensions', self.id, name), operation_route(name))
                     for name in ('telegram_status', 'telegram_delivery_get', 'telegram_delivery_resolve', 'telegram_notify'))


def operation_route(name):
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json, response, split_options
        ctx, _ = api.context(actor)
        args, options = split_options(await read_json(request))
        if options.project_id is not None:
            raise DomainError('forbidden', 'Telegram owner operations cannot select a project')
        return response(await anyio.to_thread.run_sync(lambda: api.runtime.application.invoke(ctx, name, args, options)))
    return handle


def create(config=None):
    if config is not None and (not isinstance(config, dict) or config):
        raise DomainError('invalid_installation', 'Telegram extension takes an empty configuration; its private binding is configured separately')
    return Telegram()