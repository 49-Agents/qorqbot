"""The hooks of the ``Extension`` declaration that a contract extension's code part may give Qorqbot besides its tools
(docs/EXTENSION-CONTRACT.md, section 10, rule 17): each is checked against its guard when the code part is loaded, and the
ones that make an extension act in Qorqbot's name count only while it is ``ready``.

Nothing is contacted: the extensions are small stand-ins written into temporary folders, and every value is synthetic."""
import importlib
import logging
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut import extension_registry as registry
from qorqut.agents.models import GLOBAL_CAPABILITIES
from qorqut.composition.catalog import builtin_registry
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import CalendarProvider, Extension, ExtensionSet, NativeConnection, SourceHandler
from qorqut.instance_paths import InstancePaths
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut.signoffs.privacy import PRIVATE_SIGNOFF_OPERATIONS
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry

from test_extension_setups import FreshModuleCase

MEMBERS_ADMITTED = ("policy_rules", "global_discovery_operations", "global_capabilities", "private_signoffs",
                    "signoff_outcomes", "operation_guidance", "error_statuses", "assets", "sources", "mail_accounts",
                    "calendar_providers", "native_connections", "owner_input_sources", "owner_notifications",
                    "reply_notifications")
# A classification of the extension's own tables in the form rule 17 admitted while ``history()`` was taken from an
# extension: it names only ``<id>_`` tables, so nothing but the part itself refuses it.
DECLARED_HISTORY = ("Keyed.history = lambda self: (HistoryContribution('<id>', classifications="
                    "(TableClassification('<id>_cards', PRIVATE_EXCLUDED, 'Cards of the owner, kept private.'),)),)")

PREAMBLE = '''

from pathlib import Path
from qorqut.extensions import Assets, CalendarProvider, NativeConnection, SourceHandler
from qorqut_operations.history_exports import HistoryContribution, PRIVATE_EXCLUDED, TableClassification


def _rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    return None


def _visible(context, uow):
    return True


def _outcome(row, uow, *, detail=False):
    return None


def _guidance(view):
    return "Guidance."


def _targets(uow, data, project, actor):
    return [("<id>_events", data, actor, "created", set())]


def _event_visible(service, ctx, row, uow):
    return True


def _any(*args, **kwargs):
    return ""


def _connections():
    return {}


class _Adapter:
    pass


class _Input:
    def association(self, *args, **kwargs):
        return None

    def references(self, *args, **kwargs):
        return ()

    def authorize(self, *args, **kwargs):
        return False

    def reconcile(self, *args, **kwargs):
        return None

    def record(self, *args, **kwargs):
        return None

    def evidence(self, *args, **kwargs):
        return None

    def owner_predicate(self, *args, **kwargs):
        return None


class _Partial:
    def association(self, *args, **kwargs):
        return None


class _Transport:
    def publish(self, uow, payload, service):
        return {'kind': '<id>', 'outbox_id': 'outbox-1'}


class _NoPublish:
    def send(self, uow, payload, service):
        return None

'''

# The line of each admitted member with valid values; ``<id>`` is the extension's id.
VALID = {
    "policy_rules": "Keyed.policy_rules = lambda self: {'<id>_status': _rule}",
    "global_discovery_operations": "Keyed.global_discovery_operations = lambda self: ('<id>_status',)",
    "global_capabilities": "Keyed.global_capabilities = lambda self: ('manage_<id>',)",
    "private_signoffs": "Keyed.private_signoffs = lambda self: {'<id>_status': _visible}",
    "signoff_outcomes": "Keyed.signoff_outcomes = lambda self: {'<id>_status': _outcome}",
    "operation_guidance": "Keyed.operation_guidance = lambda self: {'<id>_status': _guidance}",
    "error_statuses": "Keyed.error_statuses = lambda self: {'<id>_refused': 409}",
    "assets": ("Keyed.assets = lambda self: Assets(Path(__file__).parent / 'assets', scripts=('<id>.js',), "
               "styles=('<id>.css',))"),
    "sources": ("Keyed.sources = lambda self: (SourceHandler('<id>_events', item_type='<id>_event', targets=_targets, "
                "event_visible=_event_visible),)"),
    "mail_accounts": ("Keyed.mail_accounts = lambda self: ({'kind': 'gmail', 'account_id': 'a<id>', "
                      "'address': '<id>@example.test', 'client_id': 'c', 'client_secret': 's', 'refresh_token': 'r'},)"),
    "calendar_providers": ("Keyed.calendar_providers = lambda self: (CalendarProvider('<id>', _Adapter, "
                           "connections=_connections, sends_invitations=True), CalendarProvider('<id>_work', _Adapter))"),
    "native_connections": ("Keyed.native_connections = lambda self: (NativeConnection(name='<id>-helper', "
                           "server='<id>_helper', status=_any, entry=_any, files=_any, orientation=_any, guidance=_any, "
                           "tools=('helper_read',)),)"),
    "owner_input_sources": "Keyed.owner_input_sources = lambda self: {'<id>': _Input()}",
    "owner_notifications": "Keyed.owner_notifications = lambda self: _Transport()",
    # The hook and, beside it, the tables it reads (``reply_notification_tables`` is not a member of its own).
    "reply_notifications": ("Keyed.reply_notifications = lambda self, uow: ()\n"
                            "Keyed.reply_notification_tables = frozenset({'<id>_cards', 'agent_profiles'})"),
}

# Values that break the guard of a member: ``(declaration, what is wrong)``. The first one of each is one the old loader
# refused for another reason, so the finding must now name the member and not the part.
BROKEN = {
    "policy_rules": (
        ("{'settings_get': _rule}", "a rule for an operation of Qorqbot"),
        ("{'<id>_other': _rule}", "a rule for an operation it does not declare"),
        ("{'second_status': _rule, '<id>_status': _rule}", "a rule for another extension's operation"),
        ("{'<id>_status': 5}", "a rule that cannot be called"),
        ("('<id>_status',)", "not a map")),
    "global_discovery_operations": (
        ("('settings_get',)", "an operation of Qorqbot"),
        ("('<id>_other',)", "an operation it does not declare"),
        ("(5,)", "not a name")),
    "global_capabilities": (
        ("('read_global_context',)", "a capability of Qorqbot"),
        ("('manage_<id>', 'manage_<id>')", "a capability twice"),
        ("('Not A Name',)", "not a name")),
    "private_signoffs": (
        ("{'whatsapp_send': _visible}", "a Signoff of Qorqbot's private list"),
        ("{'settings_get': _visible}", "an operation of Qorqbot"),
        ("{'second_status': _visible}", "another extension's operation"),
        ("{'<id>_status': 5}", "a rule that cannot be called")),
    "signoff_outcomes": (
        ("{'settings_get': _outcome}", "an operation of Qorqbot"),
        ("{'<id>_other': _outcome}", "an operation it does not declare"),
        ("{'<id>_status': 5}", "a reader that cannot be called")),
    "operation_guidance": (
        ("{'settings_get': _guidance}", "an operation of Qorqbot"),
        ("{'<id>_other': _guidance}", "an operation it does not declare"),
        ("{'<id>_status': 5}", "a text that cannot be called")),
    "error_statuses": (
        ("{'refused': 409}", "a code without its id"),
        ("{'<id>': 409}", "the id alone"),
        ("{'validation_error': 409}", "a code of Qorqbot"),
        ("{'<id>_refused': 200}", "a status outside 400-599"),
        ("{'<id>_refused': '409'}", "a status that is not a number")),
    "assets": (
        ("Assets(Path(__file__).resolve().parents[3] / 'assets', scripts=('<id>.js',))", "a folder outside its own"),
        ("Assets(Path(__file__).parent / '..' / '..' / '..' / 'assets', scripts=('<id>.js',))", "a folder left by .."),
        ("'assets'", "not an Assets value")),
    "sources": (
        ("(SourceHandler('tasks'),)", "a source of Qorqbot"),
        ("(SourceHandler('<id>x_events'),)", "a source of another name"),
        ("(SourceHandler('<id>_events', item_type='task'),)", "a typed reference of Qorqbot"),
        ("(SourceHandler('<id>_events', item_type='other_event'),)", "a typed reference of another name"),
        ("(5,)", "not a source handler")),
    "calendar_providers": (
        ("(CalendarProvider('google', _Adapter),)", "a connection type that is not its own"),
        ("(CalendarProvider('<id>x', _Adapter),)", "a connection type of another name"),
        ("(CalendarProvider('<id>', _Adapter, sends_invitations='yes'),)", "invitations are not true, false or null"),
        ("(CalendarProvider('<id>', _Adapter, sends_invitations=1),)", "a number is not true, false or null"),
        ("(5,)", "not a calendar provider")),
    "owner_input_sources": (
        ("{'second': _Input()}", "an input type of another extension"),
        ("{'<id>x': _Input()}", "an input type that only starts like its id"),
        ("{'<id>': _Partial()}", "a source without all seven methods"),
        ("(('keyed', _Input()),)", "not a map")),
    "owner_notifications": (
        ("_NoPublish()", "a transport without publish"),
        ("()", "not a transport"),
        ("5", "not a transport")),
    "reply_notifications": (
        ("Keyed.reply_notification_tables = frozenset({'second_cards'})", "another extension's table"),
        ("Keyed.reply_notification_tables = frozenset({'<id>_cards', 5})", "a name that is not a table name"),
        ("Keyed.reply_notification_tables = 5", "tables that are not a collection")),
    "native_connections": (
        ("(NativeConnection(name='other-helper', server='<id>_helper', status=_any, entry=_any, files=_any, "
         "orientation=_any, guidance=_any),)", "a name that is not its own"),
        ("(NativeConnection(name='<id>-helper', server='other', status=_any, entry=_any, files=_any, "
         "orientation=_any, guidance=_any),)", "a server that is not its own"),
        ("(NativeConnection(name='<id>x', server='<id>', status=_any, entry=_any, files=_any, orientation=_any, "
         "guidance=_any),)", "a name that only starts like its id"),
        ("(5,)", "not a native connection")),
}


def declaration(ext_id, **changes):
    """The code that gives extension ``ext_id`` the admitted members; ``changes`` replaces the declaration of a member
    (None leaves it out), as the value of ``<member>`` after the equals sign for the members of ``BROKEN``, or as a whole
    line for one it declares beside its hook (``reply_notification_tables``)."""
    lines = []
    for name, line in VALID.items():
        change = changes.get(name, line)
        if change is not None and name in changes:
            change = change if change.startswith("Keyed.") else f"Keyed.{name} = lambda self: {change}"
        if change:
            lines.append(change)
    return (PREAMBLE + "\n".join(lines) + "\n").replace("<id>", ext_id)


class PartsCase(FreshModuleCase):
    """Folders of the example with admitted members written into their code, loaded as a start loads them."""

    def fresh(self):
        for name in [name for name in sys.modules if name.split(".")[0] in ("qorqut_keyed", "qorqut_second")]:
            del sys.modules[name]
        for folder in (self.downloaded / "keyed", self.downloaded / "second"):
            if folder.exists():
                shutil.rmtree(folder)

    def place_with(self, ext_id="keyed", *, ready=False, extra="", **changes):
        """The example under ``ext_id`` with the members declared, then ``extra`` code. ``ready`` gives it no set-up, so
        it is ``ready`` once recorded. Only the example gives a reminder transport, so two folders never clash over one."""
        if ext_id != "keyed":
            changes.setdefault("owner_notifications", None)
        mutate = (lambda data: data.update(setup={"kind": "none"})) if ready else None
        if ext_id == "keyed":
            folder = self.place_keyed(mutate)
        else:
            folder = self.place_renamed(ext_id)
            if mutate:
                self.manifest(folder, mutate)
        code = folder / "code" / f"qorqut_{ext_id}" / "extension.py"
        code.write_text(code.read_text() + declaration(ext_id, **changes) + extra)
        importlib.invalidate_caches()
        return folder

    def finding(self, member, ext_id="keyed"):
        return registry.load_finding(f"member_{member}", ext_id)


class AdmittedPartsTest(PartsCase):
    def test_every_admitted_member_is_a_contract_part(self):
        self.assertLessEqual(set(MEMBERS_ADMITTED), registry.CONTRACT_PARTS)

    def test_google_and_fastmail_packages_supply_their_invitation_behavior(self):
        path = list(sys.path)
        names = {"qorqut_google", "qorqut_fastmail", "qorqut_mail"}
        saved = {name: module for name, module in sys.modules.items() if name.split(".")[0] in names}
        for name in saved:
            del sys.modules[name]

        def restore():
            sys.path[:] = path
            for name in [name for name in sys.modules if name.split(".")[0] in names]:
                del sys.modules[name]
            sys.modules.update(saved)
        self.addCleanup(restore)
        paths = InstancePaths(self.root / "calendar-packages", {"app": Path(__file__).resolve().parents[1]})
        found = registry.discover(paths, selected=(), app_version="1.7.0", platform="linux")
        found = tuple(item for item in found if item.id in {"google", "fastmail", "mail"})
        from qorqut.extensions import NO_EXTENSIONS
        found, selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.assertEqual({item.id: item.findings for item in found}, {"fastmail": (), "google": (), "mail": ()})
        self.assertEqual(set(loaded), {"fastmail", "google", "mail"})
        self.assertEqual(dict(selection.calendar_sends_invitations), {"google": True, "fastmail": None})
        selection.bind_readiness(lambda ext_id: ext_id != "google")
        self.assertEqual(dict(selection.calendar_sends_invitations), {"fastmail": None})

    def test_an_extension_that_uses_every_admitted_member_loads_and_is_ready(self):
        self.place_with(ready=True)
        found, selection, loaded = self.load()
        self.assertEqual((found[0].findings, selection.ids, list(loaded)), ((), ("keyed",), ["keyed"]))
        self.assertEqual(set(selection.policy_rules), {"keyed_status"})
        self.assertEqual(selection.global_discovery_operations, frozenset({"keyed_status"}))
        self.assertEqual(selection.global_capabilities, frozenset({"manage_keyed"}))
        self.assertEqual(set(selection.private_signoffs), {"keyed_status"})
        self.assertEqual(set(selection.signoff_outcomes), {"keyed_status"})
        self.assertEqual(set(selection.operation_guidance), {"keyed_status"})
        self.assertEqual(dict(selection.error_statuses), {"keyed_refused": 409})
        self.assertEqual(selection.assets["keyed"].scripts, ("keyed.js",))
        self.assertEqual(selection.sources.sources, ("keyed_events",))
        self.assertEqual(len(selection.mail_accounts()), 1)
        self.assertEqual(set(selection.calendar_providers), {"keyed", "keyed_work"})
        self.assertEqual(dict(selection.calendar_sends_invitations), {"keyed": True, "keyed_work": None})
        self.assertEqual(set(selection.native_connections), {"keyed-helper"})
        self.assertEqual(set(selection.owner_input_sources), {"keyed"})
        self.assertEqual(selection.owner_transport()[0].id, "keyed")
        # A contract extension gives no history classification: its own tables are recorded tables, which the host
        # classifies itself.
        self.assertEqual(selection.history(), ())
        self.assertEqual(loaded["keyed"].extension.reply_notification_tables, frozenset({"keyed_cards", "agent_profiles"}))
        self.assertEqual(loaded["keyed"].extension.reply_notifications(None), ())
        installed = registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        installed.sync(self.database, self.layer)
        self.assertEqual(installed.get("keyed").status, "ready")

    def test_each_member_that_breaks_its_guard_refuses_the_folder_and_leaves_an_unrelated_extension_usable(self):
        for member, cases in BROKEN.items():
            for value, wrong in cases:
                with self.subTest(member=member, wrong=wrong):
                    self.fresh()
                    self.place_with("keyed", **{member: value})
                    self.place_with("second")
                    with self.assertLogs("qorqut.extension_registry", logging.WARNING):
                        found, selection, loaded = self.load()
                    self.assertEqual({item.id: item.findings for item in found},
                                     {"keyed": (self.finding(member),), "second": ()})
                    self.assertIn(f"{member}()", self.finding(member))
                    self.assertEqual((selection.ids, list(loaded)), (("second",), ["second"]))
                    self.assertNotIn("qorqut_keyed", sys.modules)

    def test_the_old_refusal_of_these_parts_is_gone_and_the_others_are_still_refused(self):
        self.place_with(ready=True)
        self.assertEqual(registry._unused_parts(self.load()[2]["keyed"].extension), [])
        extension = Extension()
        for name in ("owner_input_sources", "owner_notifications", "reply_notifications"):
            setattr(extension, name, lambda *args, **kwargs: ())
        self.assertEqual(registry._unused_parts(extension), [])
        extension.history = lambda: ()
        self.assertEqual(registry._unused_parts(extension), ["history"])
        extension.item_kinds = lambda: ()
        extension.agent_routes = lambda: ()
        self.assertEqual(registry._unused_parts(extension), ["agent_routes", "history", "item_kinds"])

    def test_history_is_not_taken_from_a_contract_extension_again(self):
        """A classification of its own would name its recorded tables a second time, which the history refuses."""
        self.place_with("keyed", extra="\n" + DECLARED_HISTORY.replace("<id>", "keyed") + "\n")
        self.place_with("second")
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual({item.id: item.findings for item in found},
                         {"keyed": (registry.load_finding("parts", "keyed", ["history"]),), "second": ()})
        self.assertIn("history", found[0].findings[0])
        self.assertIn("does not take from an extension yet", found[0].findings[0])
        self.assertEqual((selection.ids, list(loaded)), (("second",), ["second"]))
        self.assertNotIn("qorqut_keyed", sys.modules)

    def test_a_transport_another_extension_gives_refuses_the_later_folder(self):
        self.place_with("keyed")
        self.place_with("second", owner_notifications="_Transport()")
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual({item.id: item.findings for item in found},
                         {"keyed": (), "second": (self.finding("owner_notifications", "second"),)})
        self.assertEqual(selection.ids, ("keyed",))

    def test_the_reply_tables_alone_do_not_refuse_a_folder(self):
        tables = "Keyed.reply_notification_tables = frozenset({'<id>_cards', 'agent_profiles', 'principals'})"
        self.place_with("keyed", reply_notifications=tables)
        found, selection, loaded = self.load()
        self.assertEqual((found[0].findings, selection.ids), ((), ("keyed",)))
        self.assertEqual(loaded["keyed"].extension.reply_notifications(None), ())

    def test_a_capability_another_extension_has_refuses_the_later_folder(self):
        shared = "('manage_shared',)"
        self.place_with("keyed", global_capabilities=shared)
        self.place_with("second", global_capabilities=shared)
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual({item.id: item.findings for item in found},
                         {"keyed": (), "second": (self.finding("global_capabilities", "second"),)})
        self.assertEqual(selection.ids, ("keyed",))

    def test_a_capability_of_today_s_extension_refuses_the_folder(self):
        class Legacy(Extension):
            id = "legacy"

            def global_capabilities(self):
                return ("manage_keyed",)
        self.place_with("keyed")
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = registry.load_code(self.discover(), ExtensionSet((Legacy(),)))
        self.assertEqual((found[0].findings, selection.ids, loaded),
                         ((self.finding("global_capabilities"),), ("legacy",), {}))

    def test_a_mail_account_id_another_extension_holds_refuses_the_later_folder(self):
        account = ("({'account_id': 'ashared', 'address': 'x@example.test', 'client_id': 'c', 'client_secret': 's', "
                   "'refresh_token': 'r'},)")
        self.place_with("keyed", mail_accounts=account)
        self.place_with("second", mail_accounts=account)
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual({item.id: item.findings for item in found},
                         {"keyed": (), "second": (self.finding("mail_accounts", "second"),)})
        self.assertEqual(selection.ids, ("keyed",))

    def test_an_account_without_an_id_has_the_id_the_host_derives_from_its_address(self):
        from qorqut.mail_engine.client import account_id_for
        derived = account_id_for("x@example.test")
        bare = ("({'address': 'x@example.test', 'client_id': 'c', 'client_secret': 's', 'refresh_token': 'r'},)")
        named = ("({'account_id': %r, 'address': 'y@example.test', 'client_id': 'c', 'client_secret': 's', "
                 "'refresh_token': 'r'},)" % derived)
        self.place_with("keyed", mail_accounts=bare)
        self.place_with("second", mail_accounts=named)
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            found, selection, loaded = self.load()
        self.assertEqual(found[1].findings, (self.finding("mail_accounts", "second"),))

    def test_a_listing_that_fails_is_no_account_and_does_not_refuse(self):
        self.place_with("keyed", mail_accounts="1 / 0")
        found, selection, loaded = self.load()
        self.assertEqual((found[0].findings, selection.ids), ((), ("keyed",)))
        self.assertEqual(selection.mail_accounts(), ())


class InstallTest(PartsCase):
    """``install_code`` gives the registry the four members the registry's readers use, once the install succeeded."""

    def install(self, **arguments):
        self.place_with(ready=True, **arguments)
        found, selection, loaded = self.load()
        self.assertEqual(list(loaded), ["keyed"])
        self.installed = registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        self.installed.sync(self.database, self.layer)
        operations = builtin_registry()
        self.before = (dict(operations.extension_policy_rules), frozenset(operations.extension_global_capabilities),
                       dict(operations.extension_operation_guidance), frozenset(operations.extension_global_discovery))
        runtime = SimpleNamespace(extension_private=lambda ext_id: PrivateFolder(self.paths.instance_root, ext_id),
                                  registry=operations)
        registry.install_code(runtime, self.installed, operations)
        return operations

    def test_the_four_members_reach_the_registry_after_a_successful_install(self):
        operations = self.install()
        self.assertEqual(self.before, ({}, frozenset(), {}, frozenset()))
        self.assertEqual(self.installed.get("keyed").status, "ready")
        self.assertEqual(set(operations.extension_policy_rules), {"keyed_status"})
        self.assertEqual(operations.extension_global_capabilities, frozenset({"manage_keyed"}))
        self.assertEqual(set(operations.extension_operation_guidance), {"keyed_status"})
        self.assertEqual(operations.extension_global_discovery, frozenset({"keyed_status"}))

    def test_a_refused_extension_gives_the_registry_nothing(self):
        failing = "\ndef _fail(self, runtime):\n    raise RuntimeError('boom')\nKeyed.install = _fail\n"
        with self.assertLogs("qorqut.extension_registry", logging.WARNING):
            operations = self.install(extra=failing)
        self.assertEqual(self.installed.get("keyed").status, "needs_attention")
        self.assertEqual((dict(operations.extension_policy_rules), operations.extension_global_capabilities,
                          dict(operations.extension_operation_guidance), operations.extension_global_discovery),
                         ({}, frozenset(), {}, frozenset()))

    def test_today_s_selection_reaches_the_registry_as_before(self):
        class Legacy(Extension):
            id = "legacy"

            def catalog(self):
                return (CatalogContribution("legacy", entries=(CatalogEntry("legacy_read", False, "read"),)),)

            def policy_rules(self):
                return {"legacy_read": lambda *args, **kwargs: None}

            def global_capabilities(self):
                return ("manage_legacy",)

            def operation_guidance(self):
                return {"legacy_read": lambda view: "Legacy."}

            def global_discovery_operations(self):
                return ("legacy_read",)
        selection = ExtensionSet((Legacy(),))
        operations = builtin_registry(selection)
        self.assertEqual(set(operations.extension_policy_rules), {"legacy_read"})
        self.assertEqual(operations.extension_global_capabilities, frozenset({"manage_legacy"}))
        self.assertEqual(set(operations.extension_operation_guidance), {"legacy_read"})
        self.assertEqual(operations.extension_global_discovery, frozenset({"legacy_read"}))
        with self.assertRaises(ValueError):
            class Core(Legacy):
                def global_capabilities(self):
                    return ("manage_calendar",)
            builtin_registry(ExtensionSet((Core(),)))
        self.assertIn("manage_calendar", GLOBAL_CAPABILITIES)


class Counting(Extension):
    """An extension with every gated member, counting each time the host asks for its accounts."""
    id = "probe"

    def __init__(self):
        self.asked = []
        self.targeted = []

    def mail_accounts(self):
        self.asked.append("mail_accounts")
        return ({"address": "probe@example.test", "client_id": "c", "client_secret": "s", "refresh_token": "r"},)

    def calendar_providers(self):
        return (CalendarProvider("probe", _Adapter, connections=lambda: {"probe": {"provider": "probe"}},
                                 sends_invitations=True),)

    def native_connections(self):
        return (NativeConnection(name="probe-helper", server="probe-helper", status=_any, entry=_any, files=_any,
                                 orientation=_any, guidance=_any, roles=("ordubashy",)),)

    def sources(self):
        def targets(uow, data, project, actor):
            self.targeted.append(data)
            return [("probe_events", {"id": "1"}, actor, "created", set())]
        return (SourceHandler("probe_events", targets=targets, event_visible=lambda service, ctx, row, uow: True,
                              row=lambda uow, project, identity: {"id": identity}, pointer=("probe", lambda *a: None),
                              subscription_visible=lambda *args: True, reference=lambda *args: {}),)


class _Adapter:
    def __init__(self, identity, config, transport=None):
        self.identity = identity


def _any(*args, **kwargs):
    return ""


class Other(Extension):
    """A plain extension of today's kind, which every gate counts as always ready."""
    id = "other"

    def mail_accounts(self):
        return ({"address": "other@example.test", "client_id": "c", "client_secret": "s", "refresh_token": "r"},)

    def calendar_providers(self):
        return (CalendarProvider("other", _Adapter),)

    def native_connections(self):
        return (NativeConnection(name="other-helper", server="other-helper", status=_any, entry=_any, files=_any,
                                 orientation=_any, guidance=_any),)


class ReadinessTest(unittest.TestCase):
    """What a contract extension gives while it is not ready, and when it becomes ready: asked at each use of the
    selection, so a change of status needs no rebuild."""

    def setUp(self):
        self.probe, self.other = Counting(), Other()
        self.selection = ExtensionSet((self.probe, self.other))
        self.state = {"probe": False}
        self.selection.bind_readiness(lambda ext_id: self.state.get(ext_id, True))

    @staticmethod
    def addresses(selection):
        return sorted(account["address"] for account in selection.mail_accounts())

    def test_unbound_everything_is_ready(self):
        selection = ExtensionSet((Counting(), Other()))
        self.assertEqual(self.addresses(selection), ["other@example.test", "probe@example.test"])
        self.assertEqual(set(selection.calendar_providers), {"probe", "other"})
        self.assertEqual(set(selection.native_connections), {"probe-helper", "other-helper"})

    def test_mail_accounts_are_not_asked_for_while_the_extension_is_not_ready(self):
        self.assertEqual(self.addresses(self.selection), ["other@example.test"])
        self.assertEqual(self.probe.asked, [])
        self.state["probe"] = True
        self.assertEqual(self.addresses(self.selection), ["other@example.test", "probe@example.test"])
        self.assertEqual(self.probe.asked, ["mail_accounts"])
        self.state["probe"] = False
        self.assertEqual(self.addresses(self.selection), ["other@example.test"])
        self.assertEqual(self.probe.asked, ["mail_accounts"])

    def test_calendar_providers_and_their_connections_count_only_while_ready(self):
        providers, connections = self.selection.calendar_providers, self.selection.calendar_connections
        invitations = self.selection.calendar_sends_invitations
        self.assertEqual((set(providers), "probe" in providers, providers.get("probe"), len(providers)),
                         ({"other"}, False, None, 1))
        self.assertEqual(dict(connections), {})
        self.assertEqual(dict(invitations), {"other": None})
        self.state["probe"] = True
        self.assertEqual(set(providers), {"probe", "other"})
        self.assertIs(providers["probe"], _Adapter)
        self.assertEqual(dict(invitations), {"probe": True, "other": None})
        self.assertEqual({name: call() for name, call in connections.items()}, {"probe": {"probe": {"provider": "probe"}}})
        self.state["probe"] = False
        self.assertEqual(set(providers), {"other"})
        self.assertNotIn("probe", invitations)
        with self.assertRaises(KeyError):
            providers["probe"]

    def test_native_connections_count_only_while_ready(self):
        connections = self.selection.native_connections
        self.assertEqual((set(connections), connections.get("probe-helper")), ({"other-helper"}, None))
        self.state["probe"] = True
        self.assertEqual(set(connections), {"probe-helper", "other-helper"})
        self.assertEqual(connections["probe-helper"].server, "probe-helper")
        self.state["probe"] = False
        self.assertNotIn("probe-helper", connections)

    def test_new_events_only_while_ready_and_everything_else_of_a_source_always(self):
        handler = self.selection.sources.get("probe_events")
        self.assertEqual(handler.targets(None, {"id": "1"}, None, "actor"), [])
        self.assertEqual(self.probe.targeted, [])
        # What shows a stored event, and the rest of the handler, is there while it is not ready.
        self.assertTrue(handler.event_visible(None, None, {}, None))
        self.assertTrue(handler.subscription_visible(None, None, "1", None, None))
        self.assertEqual(handler.row(None, None, "1"), {"id": "1"})
        self.assertEqual(handler.pointer[0], "probe")
        self.assertEqual(handler.reference(), {})
        self.state["probe"] = True
        self.assertEqual(handler.targets(None, {"id": "1"}, None, "actor"),
                         [("probe_events", {"id": "1"}, "actor", "created", set())])
        self.assertEqual(self.probe.targeted, [{"id": "1"}])

    def test_the_source_of_an_extension_with_no_targets_is_left_as_declared(self):
        class Plain(Extension):
            id = "plain"

            def sources(self):
                self.handler = SourceHandler("plain_events", event_visible=lambda *args: True)
                return (self.handler,)
        plain = Plain()
        selection = ExtensionSet((plain,))
        selection.bind_readiness(lambda ext_id: False)
        self.assertIs(selection.sources.get("plain_events"), plain.handler)

    def test_calendar_operations_and_the_resolver_read_through_the_selection(self):
        from qorqut.agents.resolver import AgentConfigResolver
        from qorqut.calendar.operations import CalendarOperations
        from qorqut_operations.contracts import DomainError
        operations = CalendarOperations(SimpleNamespace(workspace=Path("/nonexistent")), config=None,
                                        providers=self.selection.calendar_providers,
                                        connections=self.selection.calendar_connections)
        operations.file_connections = lambda: {"mine": {"provider": "probe"}}
        with self.assertRaises(DomainError) as raised:
            operations.provider("mine")
        self.assertEqual(raised.exception.code, "provider_unavailable")
        self.assertEqual(set(operations.config()), {"mine"})
        self.state["probe"] = True
        self.assertEqual(set(operations.config()), {"mine", "probe"})
        self.assertIsInstance(operations.provider("mine"), _Adapter)
        resolver = AgentConfigResolver.__new__(AgentConfigResolver)
        # ``__init__`` keeps the selection's own map: it is not copied when the resolver is built.
        paths = SimpleNamespace(operations=Path("/nonexistent"), runtime=Path("/nonexistent"))
        with mock.patch("qorqut.agents.resolver.lock_paths"):
            AgentConfigResolver.__init__(resolver, None, paths, None, catalog=object(),
                                         native_connections=self.selection.native_connections)
        self.assertEqual(set(resolver.native_connections), {"probe-helper", "other-helper"})
        self.state["probe"] = False
        self.assertEqual(set(resolver.native_connections), {"other-helper"})


class ContractReadinessTest(PartsCase):
    """The binding the runtime makes: a loaded contract extension counts while its status is ``ready``, any other
    extension always."""

    def test_the_registry_says_a_loaded_extension_counts_only_while_it_is_ready(self):
        self.place_with(ready=False)
        found, selection, loaded = self.load()
        installed = registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        self.assertFalse(installed.contributes("keyed"))          # before ``sync`` nothing is recorded
        installed.sync(self.database, self.layer)
        self.assertEqual(installed.get("keyed").status, "not_set_up")
        self.assertFalse(installed.contributes("keyed"))
        self.assertTrue(installed.contributes("legacy"))           # not a loaded contract extension
        selection.bind_readiness(installed.contributes)
        self.assertEqual(len(selection.mail_accounts()), 0)
        self.assertEqual(set(selection.calendar_providers), set())
        self.assertEqual(dict(selection.calendar_sends_invitations), {})
        self.assertEqual(set(selection.native_connections), set())
        with self.database.transaction() as uow:
            installed.set_status("keyed", "ready", uow=uow)
        self.assertTrue(installed.contributes("keyed"))
        self.assertEqual(len(selection.mail_accounts()), 1)
        self.assertEqual(set(selection.calendar_providers), {"keyed", "keyed_work"})
        self.assertEqual(dict(selection.calendar_sends_invitations), {"keyed": True, "keyed_work": None})
        self.assertEqual(set(selection.native_connections), {"keyed-helper"})
        with self.database.transaction() as uow:
            installed.set_status("keyed", "needs_attention", "A note.", uow=uow)
        self.assertFalse(installed.contributes("keyed"))
        self.assertEqual(len(selection.mail_accounts()), 0)
        self.assertEqual(dict(selection.calendar_sends_invitations), {})


    def test_a_stored_event_stays_visible_while_not_set_up_and_new_events_wait_for_ready(self):
        from qorqut_operations.inbox.service import InboxService
        self.place_with(ready=False)
        found, selection, loaded = self.load()
        installed = registry.ExtensionRegistry(found, changes=self.feed, code=loaded)
        installed.sync(self.database, self.layer)
        selection.bind_readiness(installed.contributes)
        service = InboxService.__new__(InboxService)
        service.sources = selection.sources
        row = {"source_type": "keyed_events", "source_id": "1", "project_id": None, "event_type": "created"}
        handler = selection.sources.get("keyed_events")
        self.assertEqual(installed.get("keyed").status, "not_set_up")
        self.assertTrue(service.event_visible(SimpleNamespace(principal_id="recipient"), row, None))
        self.assertEqual(handler.targets(None, {"id": "1"}, None, "actor"), [])
        with self.database.transaction() as uow:
            installed.set_status("keyed", "ready", uow=uow)
        self.assertTrue(service.event_visible(SimpleNamespace(principal_id="recipient"), row, None))
        self.assertEqual(handler.targets(None, {"id": "1"}, None, "actor"),
                         [("keyed_events", {"id": "1"}, "actor", "created", set())])


class PrivateSignoffsTest(PartsCase):
    """A rule of ``private_signoffs()`` is keyed by an operation of its own extension, so the host asks it only for that
    operation, and never for the Signoffs of another extension or of Qorqbot."""

    def test_the_visibility_asks_a_rule_only_for_its_own_operation(self):
        calls = []

        class Owner(Extension):
            def __init__(self, ext_id):
                self.id = ext_id

            def catalog(self):
                return (CatalogContribution(self.id, entries=(CatalogEntry(f"{self.id}_send", True, "compound"),)),)

            def private_signoffs(self):
                return {f"{self.id}_send": lambda context, uow: calls.append(self.id) or False}
        selection = ExtensionSet((Owner("one"), Owner("two")))
        visibility = PrivateSignoffVisibility(selection.private_signoffs)
        self.assertEqual(set(visibility.rules), {"one_send", "two_send"})
        self.assertLessEqual(PRIVATE_SIGNOFF_OPERATIONS, set(visibility.operations))

        class Uow:
            def repository(self, name):
                return SimpleNamespace(get=lambda key: None)
        sql, excluded = visibility.narrow(SimpleNamespace(principal_kind="agent", principal_id="agent"), Uow())
        self.assertEqual(sorted(calls), ["one", "two"])      # once each: no rule is asked for any other name
        self.assertEqual(sorted(excluded), sorted({"one_send", "two_send", *PRIVATE_SIGNOFF_OPERATIONS}))
        self.assertEqual(visibility.rules.keys() & PRIVATE_SIGNOFF_OPERATIONS, set())

    def test_a_key_that_is_not_its_own_operation_is_refused_at_load(self):
        for key in ("whatsapp_send", "slack_send", "second_status", "tasks_get"):
            with self.subTest(key=key):
                self.fresh()
                rule = "{%r: _visible}" % key
                self.place_with("keyed", private_signoffs=rule)
                self.place_with("second")
                with self.assertLogs("qorqut.extension_registry", logging.WARNING):
                    found, selection, loaded = self.load()
                self.assertEqual(found[0].findings, (self.finding("private_signoffs"),))
                self.assertEqual(selection.ids, ("second",))


class StagedAnswerTest(unittest.TestCase):
    """A staged change loads the code part in a process of its own, which answers with the kind of the fault only; the
    sentence is written here from the kind."""

    def test_the_child_s_answer_for_a_broken_member_is_the_same_sentence(self):
        from qorqut.bootstrap.extension_tables import _sentence
        manifest = SimpleNamespace(id="keyed", factory="qorqut_keyed.extension:create")
        for member in MEMBERS_ADMITTED:
            with self.subTest(member=member):
                self.assertEqual(_sentence({"fault": f"member_{member}", "detail": None}, manifest),
                                 (f"member_{member}", registry.load_finding(f"member_{member}", "keyed")))


class ContractDocumentTest(unittest.TestCase):
    def test_the_contract_lists_each_admitted_member_with_its_guard(self):
        text = (Path(__file__).resolve().parents[2] / "docs" / "EXTENSION-CONTRACT.md").read_text()
        for member in MEMBERS_ADMITTED:
            with self.subTest(member=member):
                self.assertIn(f"`{member}()`", text)
        self.assertIn("**Parts of the declaration.**", text)


if __name__ == "__main__":
    unittest.main()
