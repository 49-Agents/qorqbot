"""The registry of installed extensions (docs/EXTENSION-CONTRACT.md): finding their folders, recording them, and copying
their plugin parts into the agentic layer.

Finding and recording are two steps. ``discover`` reads folders and manifests only: it opens no store and no agentic
layer and writes nothing, so it can run before the startup selection is read. ``ExtensionRegistry.sync`` runs once the
store and the layer are open: it records each extension that is fine, copies or updates its plugin part, and forgets an
extension whose folder is gone. The registry's other functions are what the rest of Qorqbot asks: the status of each
extension and the agents it is in effect for.

Built-in extensions are found in ``qorqut-code/extensions/<id>/`` next to the app (the same place in a source checkout, a
release folder and a download), downloaded ones in ``<instance>/extensions/<id>/``. Only folders holding
``extension.yaml`` count, so today's extensions, which are selected by ``config/extensions.json``, are not seen.
"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Mapping
import importlib
from importlib.machinery import ModuleSpec, NamespaceLoader
from dataclasses import dataclass, field, replace
import logging
import operator
import os
from pathlib import Path
import re
import sys
import threading

from qorqut_agentic.catalog import MANIFEST_NAME
from qorqut_agentic.errors import AgenticError, ConflictError, NotFoundError, UnavailableError
from qorqut_agentic.layout import import_dir
from qorqut_agentic.util import load_yaml
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.database import unit_memo
from qorqut_operations.storage.repositories import decode_row

from qorqut import extension_contract as contract
from qorqut import extension_package
from qorqut.agents.roles import profile_role
from qorqut.bootstrap import extension_deps
from qorqut.composition.installed_extensions import STATUSES, TABLE

LOGGER = logging.getLogger(__name__)
BUILT_IN, DOWNLOADABLE = contract.DELIVERIES
PLACES = {BUILT_IN: "built-in", DOWNLOADABLE: "downloaded"}
# The key of the unit memo under which a unit of work keeps the changes it made, told after its commit.
_MEMO = ("extension_registry", "changes")
ATTRIBUTION = {"actor_id": "system:extensions", "actor_kind": "system"}

# An app version: three numbers, optionally followed by a SemVer pre-release or build part, as the unreleased builds of
# ``tools/distribution/build_version.py`` are. Only the three numbers are compared.
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:[-+].*)?")
_COMPARISON = re.compile(r"(>=|<=|==|!=|>|<)([0-9]+)\.([0-9]+)\.([0-9]+)")
_OPERATORS = {">=": operator.ge, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">": operator.gt,
              "<": operator.lt}


def extension_roots(paths):
    """``(folder, delivery)`` for the two places extensions are found, built-in first."""
    return ((paths.component("app").parent / "extensions", BUILT_IN), (paths.installed_extensions, DOWNLOADABLE))


def current_platform() -> str:
    """This computer as the manifest's ``platforms`` names it: the system Qorqbot runs in there
    (``extension_deps.RUNS_IN``). A Windows computer answers ``windows``, whose word is ``linux`` today (WSL)."""
    from qorqut.connectors import host_platform
    return extension_deps.RUNS_IN[extension_deps.HOSTS[host_platform()]]


def app_version(environ=None) -> str | None:
    """This build's version where a download keeps it (``runtime/PAYLOAD.json`` under ``QORQUT_FOLDER_ROOT``, as the
    account service is told), or None for a build without one, such as a source checkout."""
    from qorqut.owner_settings import _payload_version
    root = (os.environ if environ is None else environ).get("QORQUT_FOLDER_ROOT")
    return _payload_version(root) if root and Path(root).is_absolute() else None


def version_numbers(version) -> tuple[int, int, int] | None:
    """The three numbers of an app version, or None when ``version`` is not one (a build without a version)."""
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def admits(version: str, spec: str) -> bool:
    """Whether the app version ``version`` meets ``requires.qorqbot`` (the checker's ``SPECIFIER`` grammar)."""
    numbers = version_numbers(version)
    if numbers is None:
        raise ValueError(f"{version!r} is not an app version")
    spec = spec.replace(" ", "")
    if not contract.SPECIFIER.fullmatch(spec):
        raise ValueError(f"{spec!r} is not a version specifier")
    for part in spec.split(","):
        sign, *wanted = _COMPARISON.fullmatch(part).groups()
        if not _OPERATORS[sign](numbers, tuple(int(item) for item in wanted)):
            return False
    return True


def _words(items) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


@dataclass(frozen=True)
class Found:
    """One folder holding ``extension.yaml``. ``findings`` are the reasons it is refused (the checker's, then those of
    ``discover``); ``unsupported`` is why it cannot run on this computer. With neither, it is fine."""
    id: str
    folder: Path
    delivery: str
    manifest: contract.Manifest | None
    findings: tuple[str, ...] = ()
    unsupported: str | None = None

    @property
    def refused(self) -> bool:
        return bool(self.findings)

    @property
    def fine(self) -> bool:
        return not self.findings and self.unsupported is None


def discover(paths, *, selected=(), app_version, platform, shipped=None) -> tuple[Found, ...]:
    """Every extension folder of the two places, checked. Reads files only.

    ``selected`` holds the ids of today's extensions, chosen by ``config/extensions.json``; the same id here is refused, so
    nothing is loaded twice. ``app_version`` is this build's version (None when it has none) and ``platform`` this
    computer's (``current_platform``); a build without a version does not compare ``requires.qorqbot``. ``shipped`` gives
    the managed skill names of the packages this installation ships with (``contract.skill_names_of``); it is asked only
    when a folder was found."""
    places = []
    for root, delivery in extension_roots(paths):
        if root.is_dir():
            places += [(folder, delivery) for folder in sorted(root.iterdir())
                       if folder.is_dir() and (folder / contract.MANIFEST).is_file()]
    # ``check_folders`` keeps the order of the folders it is given.
    checked = contract.check_folders([folder for folder, _ in places],
                                     shipped=shipped() if shipped and places else None).values()
    found = []
    for (folder, delivery), findings in zip(places, checked):
        try:
            manifest = contract.load_manifest(folder)
        except contract.ContractError:
            manifest = None
        ext_id = manifest.id if manifest else folder.name
        findings = list(findings)
        if manifest and manifest.delivery != delivery:
            findings.append(f"The folder is with the {PLACES[delivery]} extensions, but its manifest says the delivery "
                            f"is {manifest.delivery}.")
        if ext_id in selected:
            findings.append(f"The id {ext_id!r} is also selected in the installation's extension list.")
        if extension_deps.missing_site(folder):
            findings.append(extension_deps.missing_site(folder))
        found.append(Found(ext_id, folder.resolve(), delivery, manifest, tuple(findings)))
    return _with_unsupported(found, app_version, platform)


# -- loading the code part --------------------------------------------------------------------------------------------
NO_TABLES = "Its code declares storage(); an extension declares the tables of its own with tables()."
# The sentences a person reads when an extension's tables are refused or could not be made (``tables_note``). Each is
# one sentence whose subject is the extension, which the card or the tool result names around it.
TABLES_CHANGED = "This version changes tables it made earlier, which an update may not do."
TABLE_TAKEN = "It uses {} name that is already taken: {}."
NOT_NAMED = "Its {} {} is not named {}_…"
TABLES_NOT_FIT_ROWS = "This version's changes to its tables do not fit the data already in them."
TABLES_STATEMENT_FAILED = "A change to its tables failed in the database."
TABLES_NOT_COPIED = "Its tables were not made, because the copy of the database that is made first could not be written."
TABLES_FORM = "Its tables are declared in a form Qorqbot cannot record."
TABLES_NOT_MADE = "Its tables could not be made, because Qorqbot does not accept the way they are declared."
TABLES_NOT_MADE_NOW = "Its tables could not be made at this start."
# The kind of refusal whose cause is the declaration itself: its statements, its record or what they would change.
DECLARATION = "invalid_installation"
TABLES_AT_NEXT_START = "Its tables are made at Qorqbot's next start; until then it is not loaded."
NOT_LOADED = "Its code could not be loaded: {}."
NEEDS_FAILED = "It needs the extension {!r}, which needs attention."
CODE_FOLDER = "code"
# What the code part of a contract extension may give Qorqbot today: its tools, its install, its services, its set-up,
# its own tables and its owner routes (GET and POST under ``root/extensions/<id>``, run only once it is ``ready``), and
# the members of ``MEMBER_RULES``, each checked against its guard when the code is loaded. Any other part of the
# ``Extension`` declaration (the rest of the hooks, the other kinds of route) is refused for now: Qorqbot takes those
# parts into the whole selection before the extension is installed, so they could not be taken back.
CONTRACT_PARTS = frozenset({"catalog", "install", "services", "setup_handler", "tables", "owner_routes",
                            "policy_rules", "global_discovery_operations", "global_capabilities", "private_signoffs",
                            "signoff_outcomes", "operation_guidance", "error_statuses", "assets", "sources",
                            "mail_accounts", "calendar_providers", "native_connections", "owner_input_sources",
                            "owner_notifications", "reply_notifications"})
# The guard of each member a code part may give besides its tools, as the sentence a person reads in the refusal
# (``load_finding('member_<name>')``). "Own operations" are the tools the extension's ``catalog()`` declares.
MEMBER_RULES = {
    "policy_rules": "it must be a map from the extension's own operations to rules that can be called",
    "global_discovery_operations": "it must name only the extension's own operations",
    "global_capabilities": ("it must name each capability once, as a lowercase name that no capability of Qorqbot or of "
                            "another extension has"),
    "private_signoffs": "it must be a map from the extension's own operations to checks that can be called",
    "signoff_outcomes": "it must be a map from the extension's own operations to readers that can be called",
    "operation_guidance": "it must be a map from the extension's own operations to texts that can be called",
    "error_statuses": "each code must start with the extension's id and an underscore, and each status be 400 to 599",
    "assets": "it must be an Assets value whose folder is inside the extension's own folder",
    "sources": "each source and each typed reference must be the extension's id or start with the id and an underscore",
    "mail_accounts": "an account id may not be one that another account, of this or another extension, has",
    "calendar_providers": ("each connection type must be the extension's id or start with the id and an underscore, "
                           "and sends_invitations must be true, false or null"),
    "native_connections": ("each name and each server must be the extension's id or start with the id and a hyphen or an "
                           "underscore"),
    "owner_input_sources": ("each input type must be the extension's id or start with the id and an underscore, and each "
                            "source must have association, references, authorize, reconcile, record, evidence and "
                            "owner_predicate"),
    "owner_notifications": ("it must be None or one transport with a publish method, and at most one extension may give "
                            "one"),
    "reply_notifications": ("reply_notification_tables must name only the extension's own tables or tables of Qorqbot, "
                            "never another extension's table"),
}
MEMBER = "Its {}() does not meet the rule for it: {}."
ROUTE_METHODS = ("GET", "POST")
NOT_YET = "Its code uses {}, which this version of Qorqbot does not take from an extension yet."


@dataclass(frozen=True)
class Loaded:
    """A loaded code part: the extension and the tools its ``catalog()`` declared at load (``CatalogEntry`` values).
    ``tables`` is the canonical record row of its declared tables when they add to what the store records (they are made
    at this start), else None."""
    extension: object
    entries: tuple
    folder: Path
    tables: dict | None = None
    _imports: _Imports | None = field(default=None, kw_only=True, repr=False, compare=False)


def tables_note(ext_id, exc) -> str:
    """The sentence a person reads when the tables of ``ext_id`` are refused or could not be made, written from the kind
    of the failure (``exc``: the ``DomainError``, or the ``OSError`` of a copy that could not be written) and never from
    its text: a refusal of the declaration it cannot name more exactly blames the declaration, and any other failure
    gets a sentence that claims no cause."""
    from qorqut.bootstrap.agentic_migration import COPY_STEP
    from qorqut.composition import extension_tables as tables
    details = getattr(exc, "details", None) or {}
    if isinstance(exc, OSError) or details.get("step") == COPY_STEP:
        return TABLES_NOT_COPIED
    reason, kind, name = (details.get(key) for key in ("reason", "kind", "name"))
    if reason == tables.CHANGES_MADE:
        return TABLES_CHANGED
    if reason == tables.TAKEN and kind in ("table", "index", "trigger") and isinstance(name, str):
        return TABLE_TAKEN.format({"table": "a table", "index": "an index", "trigger": "a trigger"}[kind], name)
    if reason == tables.NOT_NAMED and kind in ("table", "index", "trigger") and isinstance(name, str):
        return NOT_NAMED.format(kind, name, ext_id)
    return {DECLARATION: TABLES_NOT_MADE, "tables_do_not_fit_rows": TABLES_NOT_FIT_ROWS,
            "tables_statement_failed": TABLES_STATEMENT_FAILED}.get(getattr(exc, "code", None), TABLES_NOT_MADE_NOW)


def tables_refused(ext_id, exc, *, logger=LOGGER, event="extension_tables_refused") -> str:
    """``tables_note``, after the log line for the developer: the code of the failure, its type and, for a refusal, its
    own text (which statement, which rule); for an ``OSError`` its type only."""
    logger.warning("%s extension=%s code=%s error=%s detail=%s", event, ext_id,
                   getattr(exc, "code", None) or "os_error", type(exc).__name__,
                   exc.message if isinstance(exc, DomainError) else "")
    return tables_note(ext_id, exc)


def declared_tables(item, extension, recorded):
    """``(row or None, finding or None)``: the extension's ``tables()`` judged against the store's record
    (``extension_tables.judge``). ``row`` is set when the declaration adds tables."""
    from qorqut.composition.extension_tables import ADDS, judge
    try:
        declared = tuple(extension.tables())
    except Exception as fault:  # noqa: BLE001 - only the kind of fault is said
        return None, NOT_LOADED.format(type(fault).__name__)
    try:
        verdict, row = judge(item.id, item.manifest.version, declared, recorded)
    except DomainError as refusal:
        return None, tables_refused(item.id, refusal)
    return (row if verdict == ADDS else None), None


def _import_folders(code):
    """The import path entries of a code folder: ``code/`` and, when its wheels are unpacked, ``deps/site/`` after it."""
    site = extension_deps.site(Path(code).parent)
    return [code, site] if site.is_dir() else [code]


_MISSING = object()


def _module_namespace(module):
    """Read the stored bindings without invoking a lazy module's attribute hooks."""
    try:
        return object.__getattribute__(module, "__dict__")
    except Exception:  # noqa: BLE001 - e.g. a blocked import held as None in sys.modules, or a module that raises
        return {}


def _import_state():
    """Names already taken, and the attributes that importing a child of an existing package could overwrite."""
    state = {}
    for name, module in sys.modules.copy().items():
        namespace = _module_namespace(module)
        state[name] = (module, namespace.copy()) if "__path__" in namespace else None
    return state


def _module_locations(module):
    """Where this module is, as best as its stored bindings can say: one location that cannot be read must not hide
    the others, nor stop the load."""
    namespace = _module_namespace(module)
    try:
        yield getattr(namespace.get("__spec__"), "origin", None) or namespace.get("__file__")
    except Exception:  # noqa: BLE001 - a custom spec's attribute can raise anything; __file__ says as much
        yield namespace.get("__file__")
    locations = namespace.get("__path__")
    try:
        yield from locations or ()
    except Exception:  # noqa: BLE001 - a replaced module's object, or a custom path, can raise anything
        # A failed initializer can vanish from sys.modules before a child's namespace path refreshes.
        # CPython keeps the last known locations in _NamespacePath._path.
        try:
            yield from getattr(locations, "_path", None) or ()
        except Exception:  # noqa: BLE001 - the last known locations can be unreadable too; the module has none
            return


def _local_modules(roots, before=()):
    """Find new modules under these roots before removing the load's search paths."""
    local = {}
    for name, module in sys.modules.copy().items():
        if name in before:
            continue
        for place in _module_locations(module):
            try:
                if not place:
                    continue
                path = Path(place)
                if path not in roots:
                    path = path.resolve()
                if any(path.is_relative_to(root) for root in roots):
                    local[name] = module
                    break
            except Exception:  # noqa: BLE001 - a stored location that is not a path says nothing; try the next one
                continue
    return local


def _namespace_spec(module):
    spec = _module_namespace(module).get("__spec__")
    if isinstance(spec, ModuleSpec) and isinstance(spec.loader, NamespaceLoader):
        return spec
    return None


@dataclass(frozen=True)
class _Imported:
    """One local addition and the binding it displaced on its parent."""
    name: str
    module: object
    package: object | None
    previous: object

    def discard(self, children):
        parent, _, child = self.name.rpartition(".")
        if sys.modules.get(self.name) is self.module:
            spec = _namespace_spec(self.module)
            if spec is not None:
                # A sibling can belong to a different registry or an independent importer. Leave the
                # original namespace in place and defer just its own cleanup to the last child.
                if children[self.name]:
                    spec._qorqut_pending = self
                    return
                if getattr(spec, "_qorqut_pending", None) is self:
                    del spec._qorqut_pending
            del sys.modules[self.name]
            children[parent] -= 1

        if self.package is None:
            return
        namespace = _module_namespace(self.package)
        if namespace.get(child) is self.module:
            if self.previous is _MISSING:
                del namespace[child]
            else:
                namespace[child] = self.previous

        if not children[parent] and sys.modules.get(parent) is self.package:
            pending = getattr(_namespace_spec(self.package), "_qorqut_pending", None)
            if isinstance(pending, _Imported) and pending.module is self.package and pending.name == parent:
                pending.discard(children)


class _Imports:
    """The entries this load inserted and the imports made during its own startup steps."""

    def __init__(self, code):
        folders = _import_folders(code)
        self.entries = tuple(map(str, folders))
        self.roots = tuple(folder.resolve() for folder in folders)
        self.modules = []

    def remember(self, before):
        added = _local_modules(self.roots, before)
        for name, module in added.items():
            parent, _, child = name.rpartition(".")
            if (existing := before.get(parent)) is not None:
                package, namespace = existing
                previous = namespace.get(child, _MISSING)
            else:
                # A namespace created in this very step can outlive this child.
                package = added.get(parent)
                if package is not None and _namespace_spec(package) is None:
                    package = None
                previous = _MISSING
            self.modules.append(_Imported(name, module, package, previous))

    def discard(self):
        if not self.modules:
            return
        # Count cached children once, including imports made outside the tracked load stages.
        children = Counter(name.rpartition(".")[0] for name in sys.modules.copy() if isinstance(name, str))
        # A later step can re-import an evicted child while the parent still points to the first copy.
        # Unwind both imports unless an independent binding has taken their place.
        for added in reversed(self.modules):
            added.discard(children)


def _forget(code, imports=None):
    """Undo this load's additions. A caller giving only a folder requests the original full unload of that folder."""
    if imports is None:
        folders = [Path(code), extension_deps.site(Path(code).parent)]
        modules = _local_modules(tuple(folder.resolve() for folder in folders)).items()
        for entry in map(str, folders):
            if entry in sys.path:
                del sys.path[len(sys.path) - 1 - sys.path[::-1].index(entry)]
        for name, module in modules:
            if sys.modules.get(name) is module:
                del sys.modules[name]
    else:
        # Code goes before the first wheel site. The last equal entry can belong to another load.
        for entry in imports.entries:
            for index, current in enumerate(sys.path):
                if current is entry:
                    del sys.path[index]
                    break
        imports.discard()
    importlib.invalidate_caches()


def _own(made, name, member):
    """Whether the extension object gives its own ``name``: judged on the object, as the selection will call it, so an
    attribute set on the instance counts as much as a method of its class."""
    value = getattr(made, name, None)
    return not (getattr(value, "__func__", None) is member and getattr(value, "__self__", None) is made)


def _unused_parts(made):
    from qorqut.extensions import Extension
    return sorted(name for name, member in vars(Extension).items()
                  if callable(member) and not name.startswith("_") and name not in CONTRACT_PARTS | {"storage"}
                  and _own(made, name, member))


# Why a code part is not loaded, as a kind and its detail (``_loaded``): the sentence is written from them here, at a
# start and for the process that loads a staged folder alike. A detail is a type name, an id, a module name from the
# manifest, or the names of ``Extension`` parts, never the text of an exception.
LOAD_FAULTS = ("other_module", "not_the_extension", "storage", "parts", "routes", "tool_prefix", "tool_twice", "setup_tools",
               "runs_tools", "fault", *(f"member_{name}" for name in MEMBER_RULES))


def load_finding(kind, ext_id, detail=None) -> str:
    """The sentence of one way a code part is not loaded (``LOAD_FAULTS``)."""
    if kind == "storage":
        return NO_TABLES
    if kind == "parts":
        return NOT_YET.format(", ".join(detail))
    if kind.startswith("member_"):
        return MEMBER.format(kind[len("member_"):], MEMBER_RULES[kind[len("member_"):]])
    return NOT_LOADED.format({
        "other_module": f"the module {detail!r} is not the one in its code folder",
        "not_the_extension": f"its factory does not make the extension {ext_id!r}",
        "routes": f"its owner routes must be GET or POST routes under 'root/extensions/{ext_id}', each segment a name",
        "tool_prefix": f"its tool names must start with {ext_id + '_'!r}",
        "tool_twice": "it declares a tool twice",
        "setup_tools": "every tool its `setup.tools` names must be a tool it declares",
        "runs_tools": "its manifest says it runs always, so it may declare no tool",
        "fault": detail}[kind])


def _routes_fit(made, ext_id) -> bool:
    """Whether every owner route ``made`` declares is an ``OwnerRoute`` for GET or POST with a handler, at a path of
    non-empty names under ``root/extensions/<id>`` (the extension's own namespace: no ``root/integrations`` and no other
    extension's). Two routes with one method and path are refused by the selection (``ExtensionSet``)."""
    from qorqut.extensions import OwnerRoute
    try:
        for route in tuple(made.owner_routes()):
            if not isinstance(route, OwnerRoute) or route.method not in ROUTE_METHODS or not callable(route.handler):
                return False
            if not isinstance(route.path, (tuple, list)):
                return False
            path = tuple(route.path)
            if path[:3] != ("root", "extensions", ext_id) or not all(isinstance(part, str) and part for part in path):
                return False
    except TypeError:
        return False
    return True


def _named(name, ext_id, joiners="_") -> bool:
    """Whether ``name`` is the extension's id or starts with the id and one of ``joiners``."""
    return isinstance(name, str) and (name == ext_id or any(name.startswith(ext_id + joiner) for joiner in joiners))


def _operation_map_fits(value, own) -> bool:
    """A map from the extension's own operations to things that can be called."""
    return isinstance(value, Mapping) and all(key in own and callable(item) for key, item in value.items())


def _fits(check, make) -> bool:
    """``check(make())``; a part of a shape the check cannot read does not fit. Any other fault of the extension's code
    is its own and is raised."""
    try:
        return bool(check(make()))
    except (TypeError, AttributeError, ValueError):
        return False


def _reply_tables_fit(made, ext_id, others=()) -> bool:
    """The guard of ``reply_notifications``: the tables its hook declares it reads (``reply_notification_tables``) are the
    extension's own or Qorqbot's, never another extension's. ``None`` follows every write and is allowed. The hook itself
    gives no value to judge: the host calls it with a unit of work."""
    declared = getattr(made, "reply_notification_tables", None)
    try:
        names = () if declared is None else tuple(declared)
    except TypeError:
        return False
    return all(isinstance(name, str) and (_named(name, ext_id)
                                          or not any(name.startswith(other + "_") for other in others))
               for name in names)


def _broken_member(made, folder, own, ext_id, others=()):
    """The first of ``MEMBER_RULES`` whose declaration breaks its guard, or None. The guards that compare an extension with
    the others are ``load_code``'s (``_clash``); ``others`` are the ids of the other extensions selected at this start,
    which ``reply_notifications`` also names tables by."""
    from qorqut.agents.models import GLOBAL_CAPABILITIES
    from qorqut.extensions import (OWNER_INPUT_SOURCE_METHODS, SOURCE_KEY, Assets, CalendarProvider,
                                   NativeConnection, SourceHandler)

    def capabilities(value):
        names = tuple(value)
        return (all(isinstance(name, str) and SOURCE_KEY.fullmatch(name) and name not in GLOBAL_CAPABILITIES for name in names)
                and len(set(names)) == len(names))

    def statuses(value):
        return isinstance(value, Mapping) and all(
            isinstance(code, str) and len(code) > len(ext_id) + 1 and code.startswith(ext_id + "_")
            and type(status) is int and 400 <= status <= 599 for code, status in value.items())

    def assets(value):
        return value is None or (isinstance(value, Assets) and value.directory.resolve().is_relative_to(folder.resolve()))

    def sources(value):
        return all(isinstance(handler, SourceHandler) and _named(handler.source, ext_id)
                   and (handler.item_type is None or _named(handler.item_type, ext_id)) for handler in tuple(value))

    def providers(value):
        return all(isinstance(provider, CalendarProvider) and _named(provider.name, ext_id)
                   and (provider.sends_invitations is None or type(provider.sends_invitations) is bool)
                   for provider in tuple(value))

    def connections(value):
        return all(isinstance(connection, NativeConnection) and _named(connection.name, ext_id, "-_")
                   and _named(connection.server, ext_id, "-_") for connection in tuple(value))

    def input_sources(value):
        return isinstance(value, Mapping) and all(
            isinstance(name, str) and _named(name, ext_id)
            and all(callable(getattr(source, method, None)) for method in OWNER_INPUT_SOURCE_METHODS)
            for name, source in value.items())

    def owner_notifications(value):
        return value is None or callable(getattr(value, "publish", None))

    checks = {
        "policy_rules": lambda value: _operation_map_fits(value, own),
        "global_discovery_operations": lambda value: all(isinstance(name, str) and name in own for name in tuple(value)),
        "global_capabilities": capabilities,
        "private_signoffs": lambda value: _operation_map_fits(value, own),
        "signoff_outcomes": lambda value: _operation_map_fits(value, own),
        "operation_guidance": lambda value: _operation_map_fits(value, own),
        "error_statuses": statuses, "assets": assets, "sources": sources, "calendar_providers": providers,
        "native_connections": connections, "owner_input_sources": input_sources,
        "owner_notifications": owner_notifications}
    for name in MEMBER_RULES:
        # ``mail_accounts`` is asked when the extension joins the others, ``_clash``; so is the "at most one" half of
        # ``owner_notifications`` (its shape is judged here).
        # ``reply_notifications`` keeps its tables beside its hook, so it is judged on the object (``_reply_tables_fit``).
        broken = (not _reply_tables_fit(made, ext_id, others) if name == "reply_notifications"
                  else name in checks and not _fits(checks[name], getattr(made, name)))
        if broken:
            return name
    return None


def _account_ids(accounts) -> list[str]:
    """The engine ids of the accounts as the host reads them: the given ``account_id``, else the one derived from the
    address."""
    from qorqut.mail_engine.client import account_id_for
    return [account.get("account_id") or account_id_for(account.get("address", "")) for account in accounts
            if isinstance(account, Mapping)]


def _clash(extension, others):
    """The member of ``MEMBER_RULES`` in which ``extension`` clashes with the extensions already selected, or None: an
    owner reminder transport another one gives, a global capability another has, or a mail account id another has (or that
    it holds twice). The accounts are asked as the host asks, so one that cannot be listed counts as none."""
    if extension.owner_notifications() is not None and any(
            other.owner_notifications() is not None for other in others.extensions):
        return "owner_notifications"
    if set(extension.global_capabilities()) & others.global_capabilities:
        return "global_capabilities"
    try:
        ids = _account_ids(tuple(extension.mail_accounts()))
        # The other extensions are asked only when this one has accounts.
        taken = set(_account_ids(others.mail_accounts())) if ids else set()
    except Exception:  # noqa: BLE001 - the host would take the listing as none
        return None
    return "mail_accounts" if len(set(ids)) != len(ids) or set(ids) & taken else None


def _loaded(item, others=()):
    """``(Loaded, None)`` for a fine folder, with its ``code/`` folder on the import path, or ``(None, (kind, detail))``
    to refuse the folder with (``LOAD_FAULTS``). Only the factory, ``catalog()``, ``owner_routes()`` and the declarations
    of ``MEMBER_RULES`` (each judged against its guard) run. ``others`` are the ids of the other extensions selected at
    this start. A refused folder leaves the import path and the imported modules as they were."""
    from qorqut.extensions import Extension
    code = item.folder / CODE_FOLDER
    module_name, _, attribute = item.manifest.factory.partition(":")
    # After the app's own packages, so the app's distributions always win; every extension's code/ before any deps/site,
    # so no wheel takes the name of another extension's package.
    imports = _Imports(code)
    sites = [index for index, entry in enumerate(sys.path) if extension_deps.is_site(entry)]
    before = _import_state()
    sys.path.insert(sites[0] if sites else len(sys.path), imports.entries[0])
    sys.path.extend(imports.entries[1:])
    problem = None
    try:
        module = importlib.import_module(module_name)
        origin = Path(getattr(module, "__file__", None) or "").resolve()
        local = origin.is_relative_to(code)
        made = getattr(module, attribute)() if local else None
        if not local:
            problem = ("other_module", module_name)
        elif not isinstance(made, Extension) or made.id != item.id:
            problem = ("not_the_extension", None)
        elif _own(made, "storage", Extension.storage):
            problem = ("storage", None)
        elif _unused_parts(made):
            problem = ("parts", _unused_parts(made))
        elif not _routes_fit(made, item.id):
            problem = ("routes", None)
        else:
            entries = tuple(entry for contribution in made.catalog() for entry in contribution.entries)
            names = [entry.name for entry in entries]
            wrong = [name for name in names if not (isinstance(name, str) and name.startswith(item.id + "_"))]
            if wrong:
                problem = ("tool_prefix", None)
            elif len(set(names)) != len(names):
                problem = ("tool_twice", None)
            elif not set(item.manifest.setup_tools) <= set(names):
                problem = ("setup_tools", None)
            elif item.manifest.runs == contract.RUNS_ALWAYS and names:
                problem = ("runs_tools", None)
            else:
                broken = _broken_member(made, item.folder, set(names), item.id, others)
                if broken is not None:
                    problem = (f"member_{broken}", None)
    except Exception as problem_raised:  # noqa: BLE001 - the folder is refused; only the kind of fault is said
        problem = ("fault", type(problem_raised).__name__)
    imports.remember(before)
    if problem is not None:
        _forget(code, imports)
        return None, problem
    return Loaded(made, entries, code, _imports=imports), None


def _load(item, others=()):
    """The ``Loaded`` code part of a fine folder, with its ``code/`` folder on the import path, or the finding to refuse
    the folder with (``_loaded``, ``load_finding``)."""
    made, problem = _loaded(item, others)
    return (made, None) if made is not None else (None, load_finding(problem[0], item.id, problem[1]))


def failed_dependents(found, refused):
    """The fine folders blocked by ``refused``, with the first blocked requirement of each one."""
    refused = set(refused)
    blocked = set(refused)
    while True:
        more = {item.id for item in found if item.fine and item.manifest is not None
                and any(other in blocked for other in item.manifest.requires_extensions)} - blocked
        if not more:
            break
        blocked.update(more)
    return {item.id: next(other for other in item.manifest.requires_extensions if other in blocked)
            for item in found if item.fine and item.manifest is not None and item.id in blocked - refused}


def load_code(found, selection, *, recorded=()):
    """Add the code part of each fine found folder with ``code.factory`` to ``selection`` (today's ``ExtensionSet``).

    ``recorded`` is what the store records of extension tables (``extension_tables.recorded``); each declaration of
    ``tables()`` is judged against it, and one that is refused refuses the folder.

    Answers ``(found, selection, loaded)``: the folders with a refusal added to each one whose code could not be loaded,
    the selection with the loaded extensions added, and the ``Loaded`` code parts by id. A folder that is refused or
    cannot run here is not loaded. With nothing to load, ``found`` and ``selection`` come back as they were given and the
    import path is not touched. Loading runs only the factory, ``catalog()``, ``owner_routes()`` and the declarations of
    ``MEMBER_RULES``, and asks ``mail_accounts()`` for the ids of its accounts (``_clash``): Qorqbot installs the
    extension later (``install_code``), and nothing else of it runs before it is set up and in effect."""
    from qorqut.extensions import ExtensionSet
    checked, loaded, chosen, refused = [], {}, selection, set()
    # The ids of the other extensions this start selects: ``reply_notification_tables`` may name none of their tables.
    others = frozenset(other.id for other in found) | frozenset(selection.ids)
    for item in found:
        if not item.fine or item.manifest.factory is None:
            checked.append(item)
            continue
        made, problem = _load(item, others - {item.id})
        if made is not None:
            before = _import_state()
            row, problem = declared_tables(item, made.extension, recorded)
            if problem is None and (clash := _clash(made.extension, chosen)) is not None:
                problem = load_finding(f"member_{clash}", item.id)
            if problem is None:
                try:
                    chosen = ExtensionSet((*chosen.extensions, made.extension))
                except Exception as refusal:  # noqa: BLE001 - only the kind of fault is said
                    problem = NOT_LOADED.format(type(refusal).__name__)
            made._imports.remember(before)
            if problem is not None:
                _forget(made.folder, made._imports)
                made = None
            else:
                made = replace(made, tables=row)
        if made is None:
            LOGGER.warning("extension_not_loaded extension=%s", item.id)
            item = replace(item, findings=(*item.findings, problem))
            refused.add(item.id)
        else:
            loaded[item.id] = made
        checked.append(item)
    for ext_id, provider in failed_dependents(checked, refused).items():
        checked, chosen, loaded = unload(checked, chosen, loaded, ext_id, NEEDS_FAILED.format(provider))
    return (tuple(checked), chosen if loaded else selection, loaded)


def unload(found, selection, loaded, ext_id, finding):
    """Refuse a folder and take its loaded code part back out; answers the three again."""
    from qorqut.extensions import ExtensionSet
    made = loaded.get(ext_id)
    if made is not None:
        _forget(made.folder, made._imports)
    LOGGER.warning("extension_not_loaded extension=%s", ext_id)
    found = tuple(replace(item, findings=(*item.findings, finding)) if item.id == ext_id else item for item in found)
    loaded = {key: value for key, value in loaded.items() if key != ext_id}
    if made is not None:
        selection = ExtensionSet(tuple(extension for extension in selection.extensions if extension.id != ext_id))
    return found, selection, loaded


class _Collecting:
    """The operation registry as a contract extension's ``install`` sees it: what it registers is collected; what it
    reads is read from the real registry."""

    def __init__(self, operations):
        self.descriptors, self._operations = [], operations

    def register(self, descriptor):
        self.descriptors.append(descriptor)

    def __getattr__(self, name):
        return getattr(self._operations, name)


class _InstallView:
    """The runtime as a contract extension's ``install`` sees it: every attribute of the runtime, except that its
    ``registry`` collects, and that what ``install`` sets lands here and not on the runtime."""

    def __init__(self, runtime, registry):
        object.__setattr__(self, "_runtime", runtime)
        object.__setattr__(self, "registry", registry)

    def __getattr__(self, name):
        return getattr(self._runtime, name)


def install_code(runtime, extensions, operations):
    """Install each loaded code part on the open operation registry ``operations``, or refuse its folder.

    ``install`` runs against a view of the runtime whose registry only collects. The extension is then installed only
    when every tool it registered is one its ``catalog()`` declared at load and every declared one is registered, none
    is already a tool of Qorqbot, and the whole set passes the registry's own checks on a scratch registry. Only then
    are its tools declared and registered for real; otherwise nothing of it is, and the folder needs attention with a
    note naming the kind of fault.

    The view does not stop ``install`` from reaching the real registry another way, so the result is checked too: a
    name that appeared on the real registry during ``install`` refuses the extension, and that name stays routed to the
    refused extension (``extension_of``), so it is listed for no agent and callable by none. The registry has no way to
    take a name back out."""
    from qorqut_operations.application.registry import OperationRegistry
    from qorqut.composition.catalog import add_extension_hooks

    def names():
        return {entry.name for entry in operations.entries()} | {d.name for d in operations.installed()}

    def needs(ext_id):
        item = extensions._found(ext_id)
        return item.manifest.requires_extensions if item is not None and item.manifest is not None else ()

    pending, order = list(extensions.code), []
    while pending:
        ext_id = next(ext_id for ext_id in pending if not any(other in pending for other in needs(ext_id)))
        pending.remove(ext_id)
        order.append(ext_id)
    for ext_id in order:
        item = extensions.code.get(ext_id)
        if item is None:
            continue
        collected = _Collecting(operations)
        problem = None
        core = names()
        before = _import_state() if item._imports is not None else None
        try:
            item.extension.install(_InstallView(runtime, collected))
            declared = {entry.name for entry in item.entries}
            registered = sorted(str(descriptor.name) for descriptor in collected.descriptors)
            aliases = [alias for descriptor in collected.descriptors for alias in descriptor.aliases]
            hooks = {"capabilities": tuple(item.extension.global_capabilities()),
                     "policy_rules": dict(item.extension.policy_rules()),
                     "operation_guidance": dict(item.extension.operation_guidance()),
                     "global_discovery": tuple(item.extension.global_discovery_operations())}
        except Exception as fault:  # noqa: BLE001 - the extension's own code: only the kind of fault is said
            problem = NOT_LOADED.format(type(fault).__name__)
        stray = names() - core
        if problem is not None:
            pass
        elif stray:
            problem = NOT_LOADED.format("it registers tools outside its install")
        elif registered != sorted(declared):
            problem = NOT_LOADED.format("the tools it registers are not the tools it declares")
        elif any(not (isinstance(alias, str) and alias.startswith(ext_id + "_")) for alias in aliases):
            problem = NOT_LOADED.format(f"its tool names must start with {ext_id + '_'!r}")
        elif (declared | set(aliases)) & core or any(operations.known(alias) for alias in aliases):
            problem = NOT_LOADED.format("it declares a tool Qorqbot already has")
        else:
            try:
                scratch = OperationRegistry(item.entries)
                for descriptor in collected.descriptors:
                    scratch.register(descriptor)
            except Exception as fault:  # noqa: BLE001 - what it registers fails the registry's own checks
                problem = NOT_LOADED.format(type(fault).__name__)
        if item._imports is not None:
            item._imports.remember(before)
        if problem is not None:
            extensions.refuse_code(ext_id, problem, stray=stray)
            for dependent, provider in failed_dependents(extensions.found, {ext_id}).items():
                if dependent not in extensions._unloaded:
                    extensions.refuse_code(dependent, NEEDS_FAILED.format(provider))
            continue
        extensions._registered[ext_id] = set(declared)
        for entry in item.entries:
            operations.declare(entry)
        for descriptor in collected.descriptors:
            operations.register(descriptor)
        # Its policy rules, capabilities, guidance and global discovery reach the registry's readers only now, with its tools.
        add_extension_hooks(operations, **hooks)


def _with_unsupported(found, app_version, platform):
    result, brought = [], {}
    for item in found:
        reason = None
        manifest = item.manifest
        if not item.refused:
            if platform not in manifest.platforms:
                reason = f"It runs only on {_words(manifest.platforms)}, not on {platform}."
            # A build without a version number (a source checkout) does not compare ``requires.qorqbot``.
            elif version_numbers(app_version) is not None and not admits(app_version, manifest.requires_qorqbot):
                reason = f"It needs Qorqbot {manifest.requires_qorqbot}, and this is Qorqbot {app_version}."
            # Unpacked at its install against the app of then: after an app update it may no longer fit. Judged with
            # what the extensions before it bring; a judgement that fails is its sentence (``findings`` never raises).
            elif extension_deps.site(item.folder).is_dir():
                reason = extension_deps.findings(item.folder, installed=True, other=brought)
        result.append(replace(item, unsupported=reason))
        if reason is None and not item.refused and extension_deps.site(item.folder).is_dir():
            for name, holders in extension_deps.held([item.folder]).items():
                brought.setdefault(name, []).extend(holders)
    # A component of two or more extensions that can reach each other is a dependency cycle.
    manifests = {item.id: item.manifest for item in result if not item.refused and item.manifest is not None}
    graph = {ext_id: tuple(other for other in manifest.requires_extensions if other in manifests)
             for ext_id, manifest in manifests.items()}
    reverse = {ext_id: [] for ext_id in graph}
    for ext_id, required in graph.items():
        for other in required:
            reverse[other].append(ext_id)
    seen, finished = set(), []
    for start in graph:
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(graph[start]))]
        while stack:
            ext_id, required = stack[-1]
            other = next(required, None)
            if other is None:
                finished.append(ext_id)
                stack.pop()
            elif other not in seen:
                seen.add(other)
                stack.append((other, iter(graph[other])))
    seen, cycles = set(), {}
    for start in reversed(finished):
        if start in seen:
            continue
        component, pending = set(), [start]
        while pending:
            ext_id = pending.pop()
            if ext_id in seen:
                continue
            seen.add(ext_id)
            component.add(ext_id)
            pending.extend(reverse[ext_id])
        if len(component) > 1:
            reason = "It is part of a dependency cycle with {}.".format(", ".join(repr(ext_id) for ext_id in sorted(component)))
            cycles.update(dict.fromkeys(component, reason))
    result = [replace(item, unsupported=cycles[item.id]) if item.id in cycles and not item.refused else item
              for item in result]
    # An extension that needs another is unsupported while that one is missing, refused or itself unsupported.
    changed = True
    while changed:
        changed = False
        fine = {item.id for item in result if item.fine}
        for index, item in enumerate(result):
            missing = [other for other in (item.manifest.requires_extensions if item.fine else ()) if other not in fine]
            if missing:
                here = any(other.id == missing[0] and not other.refused for other in result)
                why = "cannot run on this computer" if here else "is not installed"
                result[index] = replace(item, unsupported=f"It needs the extension {missing[0]!r}, which {why}.")
                changed = True
    return tuple(result)


# The agents that exist: those the owner's agents list shows (``agents_list`` without ``include_inactive``), so retired
# and switched-off agents are left out.
_AGENTS = "SELECT agent_id, profile_json FROM agent_profiles WHERE status='active' ORDER BY agent_id"


def _agents(connection) -> dict:
    """The agents that exist, each with its role id."""
    return {row["agent_id"]: profile_role(row) for row in connection.execute(_AGENTS)}


def _wanted(manifest, switches, agent_id, role) -> bool:
    """Whether the extension is on for the agent, ready or not: the switch somebody made, else whether the agent's role is
    in ``agents.on_after_setup``. Never for a role outside ``agents.allowed``."""
    if role not in manifest.agents_allowed:
        return False
    switch = switches.get(agent_id)
    return switch if switch is not None else role in manifest.agents_on_after_setup


@dataclass(frozen=True)
class InstalledExtension:
    """One found extension as the registry reports it. A refused one has the status ``needs_attention`` with its first
    finding as the note; one that cannot run here has ``unsupported``. ``status`` is None only before ``sync``.
    ``agents`` are the agents that exist that it is in effect for, or would be once it is ready, and ``roles`` are their
    role ids."""
    id: str
    folder: Path
    delivery: str
    manifest: contract.Manifest | None
    version: str | None
    status: str | None
    note: str | None
    agents: tuple[str, ...]
    refused_findings: tuple[str, ...]
    package_id: str | None
    name: str | None = None
    summary: str | None = None
    roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class Change:
    """What a commit changed for an extension. ``what`` is ``status``, ``switch`` or ``plugin``; ``agent_id`` is the agent
    a switch was for; ``affected`` are the agents whose set of extensions in effect changed."""
    extension: str
    what: str
    agent_id: str | None = None
    affected: tuple[str, ...] = ()


class _Refused(Exception):
    """The plugin part of a fine folder cannot go into the agentic layer."""


class ExtensionRegistry:
    """The found extensions of this process and their rows in the store.

    An extension is in effect for an agent while it is installed and ``ready``, the agent's role is in the manifest's
    ``agents.allowed``, and the agent's switch is on, or, with no switch, its role is in ``agents.on_after_setup``.

    Reads take the caller's ``connection`` when it has one (one database read, the same one that composes an agent's
    configuration or checks a call) and otherwise read the store themselves; writes take the caller's ``uow`` and change
    nothing outside it. ``changes`` is the process's change feed: subscribers are told after each commit that wrote to
    the registry. ``code`` holds the loaded code parts by id (``load_code``): the tools each one declares are its own,
    listed for and callable by an agent only while the extension is in effect for it."""

    def __init__(self, found, *, changes=None, code=None, offered=()):
        self.found = tuple(found)
        # Index entries with no folder (``extension_index.offered``): ``not_installed`` or ``unsupported``, never stored.
        self.offered = tuple(offered)
        self.code = dict(code or {})
        # The ids of every code part loaded at this start, also once refused: none of them is installed as today's are.
        self.loaded = frozenset(self.code)
        self._operations = {entry.name: ext_id for ext_id, item in self.code.items() for entry in item.entries}
        # Code parts refused after loading (``install_code``), with the note; kept across ``sync``.
        self._unloaded: dict[str, str] = {}
        # The names each code part has on the operation registry (``install_code``).
        self._registered: dict[str, set] = {}
        self.database = None
        self.layer = None
        # The agentic view (``qorqut.agentic.view``), set by runtime composition: ``sync`` judges each layer copy with it.
        self.view = None
        self._refusals: dict[str, tuple[str, ...]] = {}
        # Rows ``sync`` could not remove (the folder is gone but the layer refused to remove the package), with the note.
        self._lingering: dict[str, str] = {}
        # Extensions whose id names a layer package that was not made from them: that package is not theirs to route.
        self._foreign: set[str] = set()
        # The ids ``sync`` recorded for the first time in this process (``recorded_now``).
        self._recorded: list[str] = []
        self._subscribers = []
        self._pending = threading.local()
        if changes is not None:
            changes.add_commit_listener(self.committed)

    # ----- what was found -------------------------------------------------------------------------------------------

    def in_use(self) -> bool:
        """Whether any extension was found at this start, still has a row whose folder is gone, or is offered by the
        index. Only then are the tools that manage extensions (``extension_operations.MANAGING``) any agent's."""
        return bool(self.found or self._lingering or self.offered)

    def routes_tools(self) -> bool:
        """Whether any tool is routed to an extension (one loaded, or one refused with stray tools)."""
        return bool(self._operations)

    def extension_of(self, operation) -> str | None:
        """The id of the loaded extension that declares the tool ``operation``, or None for every other tool."""
        return self._operations.get(operation)

    def open_setup_tools(self, agent_id, *, connection=None, role=None) -> frozenset[str]:
        """The tools named in ``setup.tools`` that are the agent's whatever the extension's status is: those of a loaded
        extension (found fine, not refused, not unsupported, its code part loaded) whose ``agents.allowed`` holds the agent's
        role, unless the agent was explicitly switched off for it. The agent's role is read from its profile unless the caller,
        already holding the profile, gives it. Every other tool of an extension keeps the gate of ``in_effect``."""
        def read(found):
            known = role
            if known is None:
                profile = found.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
                known = profile_role(profile) if profile is not None else None
            rows = self._rows(found)
            names = set()
            for ext_id, item in self.code.items():
                installed = self._installed(ext_id)
                if (installed is None or installed.unsupported or not installed.manifest.setup_tools
                        or known not in installed.manifest.agents_allowed):
                    continue
                row = rows.get(ext_id)
                if row is not None and row["switches_json"].get(agent_id) is False:
                    continue
                names.update(installed.manifest.setup_tools)
            return frozenset(names)
        return self._reading(connection, read, frozenset())

    def contributes(self, ext_id) -> bool:
        """Whether what the extension gives Qorqbot to use counts now (``ExtensionSet.bind_readiness``): always for an
        extension that is not a loaded contract extension, and for a loaded one only while its status is ``ready``, as
        ``get`` reports it (an extension that needs attention or cannot run here is not)."""
        return ext_id not in self.loaded or self.get(ext_id).status == "ready"

    def setup_handler(self, ext_id):
        """The ``SetupHandler`` of a loaded extension (asked for after ``install``), or None."""
        item = self.code.get(ext_id)
        return item.extension.setup_handler() if item is not None else None

    def recorded_now(self):
        """The ids ``sync`` recorded for the first time in this process, in the order it recorded them.

        A start uses them to write the status each set-up reports for a private folder that already holds one
        (``ExtensionSetups.kept_new``), as an install that finds a kept folder does."""
        return tuple(self._recorded)

    def refuse_code(self, ext_id, finding, *, stray=()):
        """Refuse a loaded code part at start: it is no longer loaded, its folder is taken off the import path, and it
        shows as ``needs_attention`` with ``finding`` until the next start. The tools of it that are on the operation
        registry stay routed to it, with ``stray``, the names it put there outside its install: a registered tool cannot
        be taken back out, and routed to an extension in effect for nobody it is listed for no agent and callable by
        none. A declared name that never reached the registry is routed to nobody, so a tool of Qorqbot is never one."""
        item = self.code.pop(ext_id, None)
        kept = self._registered.get(ext_id, set()) | set(stray)
        self._operations = {name: owner for name, owner in self._operations.items() if owner != ext_id or name in kept}
        self._operations.update(dict.fromkeys(stray, ext_id))
        self._registered[ext_id] = kept
        self._unloaded[ext_id] = finding
        if item is not None:
            _forget(item.folder, item._imports)
        LOGGER.warning("extension_not_loaded extension=%s", ext_id)

    def _found(self, ext_id):
        return next((item for item in self.found if item.id == ext_id), None)

    def _findings(self, item) -> tuple[str, ...]:
        unloaded = (self._unloaded[item.id],) if item.id in self._unloaded else ()
        return item.findings + unloaded + self._refusals.get(item.id, ())

    def _installed(self, ext_id):
        """The found extension ``ext_id`` when it is fine and its plugin part was not refused, else None."""
        item = self._found(ext_id)
        return item if item is not None and item.fine and not self._findings(item) else None

    def _usable(self, ext_id):
        item = self._found(ext_id)
        if item is None:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        findings = self._findings(item)
        if findings:
            raise DomainError("invalid_transition", f"The extension {ext_id!r} needs attention: {findings[0]}")
        if item.unsupported:
            raise DomainError("invalid_transition", f"The extension {ext_id!r} cannot run on this computer: "
                                                    f"{item.unsupported}")
        return item

    # ----- rows ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _rows(connection, ext_id=None) -> dict:
        if ext_id is None:
            found = connection.execute(f"SELECT * FROM {TABLE}")
        else:
            found = connection.execute(f"SELECT * FROM {TABLE} WHERE id=?", (ext_id,))
        return {row["id"]: decode_row(row) for row in found}

    def _reading(self, connection, read, empty):
        """``read(connection)`` on the caller's connection, else on a read of the registry's own; ``empty`` before
        ``sync``."""
        if connection is not None:
            return read(connection)
        if self.database is None:
            return empty
        with self.database.read() as uow:
            return read(uow.connection)

    def _state(self, connection, ext_id=None):
        """The rows and the agents that exist, from one read."""
        return self._reading(connection, lambda found: (self._rows(found, ext_id), _agents(found)), ({}, {}))

    def _row(self, uow, ext_id):
        row = self._rows(uow.connection, ext_id).get(ext_id)
        if row is None:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        return row

    def _wanted_by(self, row, agents) -> tuple[str, ...]:
        """The agents of ``agents`` the row's extension is in effect for, or would be once it is ready."""
        item = self._installed(row["id"])
        if item is None:
            return ()
        return tuple(agent for agent, role in agents.items()
                     if _wanted(item.manifest, row["switches_json"], agent, role))

    def _in_effect(self, row, agent_id, role) -> bool:
        item = self._installed(row["id"])
        return bool(item is not None and row["status"] == "ready"
                    and _wanted(item.manifest, row["switches_json"], agent_id, role))

    def _effect_of(self, row, agents) -> tuple[str, ...]:
        """The agents of ``agents`` the row's extension is in effect for now."""
        return self._wanted_by(row, agents) if row is not None and row["status"] == "ready" else ()


    def _entry(self, item, row, agents) -> InstalledExtension:
        findings = self._findings(item)
        if findings:
            status, note = "needs_attention", findings[0]
        elif item.unsupported:
            status, note = "unsupported", item.unsupported
        elif row is not None:
            status, note = row["status"], row["note"]
        else:
            status = note = None
        wanted = self._wanted_by(row, agents) if row else ()
        roles = {agents[agent] for agent in wanted if agents.get(agent)}
        return InstalledExtension(
            item.id, item.folder, item.delivery, item.manifest, item.manifest.version if item.manifest else None,
            status, note, wanted, findings,
            extension_package.package_id(item.id) if row is not None and row["package_revision"] else None,
            item.manifest.name if item.manifest else None, item.manifest.summary if item.manifest else None,
            tuple(sorted(roles)))

    # ----- reads ---------------------------------------------------------------------------------------------------

    def _gone(self, ext_id, row) -> InstalledExtension:
        """A row ``sync`` could not remove: its folder is gone, and it needs attention."""
        note = self._lingering[ext_id]
        return InstalledExtension(ext_id, None, None, None, None, "needs_attention", note, (), (note,),
                                  extension_package.package_id(ext_id) if row and row["package_revision"] else None)

    def list(self, *, connection=None) -> list[InstalledExtension]:
        """Every found extension, in the order of the places and folder names, then each one whose folder is gone and
        whose row could not be removed, then the index entries not installed. Only ``list`` shows index entries; every
        other read and write knows installed extensions only."""
        rows, agents = self._state(connection)
        return ([self._entry(item, rows.get(item.id), agents) for item in self.found]
                + [self._gone(ext_id, rows.get(ext_id)) for ext_id in sorted(self._lingering)]
                + [entry for entry in self.offered if entry.id not in self._lingering])

    def get(self, ext_id, *, connection=None) -> InstalledExtension:
        item = self._found(ext_id)
        if item is None and ext_id not in self._lingering:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        rows, agents = self._state(connection, ext_id)
        return self._gone(ext_id, rows.get(ext_id)) if item is None else self._entry(item, rows.get(ext_id), agents)

    def in_effect(self, agent_id, *, connection=None, role=None) -> tuple[tuple[str, str, str | None], ...]:
        """``(id, version, package revision)`` of each extension in effect for the agent, by id. The agent's role is read
        from its profile unless the caller, already holding the profile, gives it."""
        def read(found):
            known = role
            if known is None:
                profile = found.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
                known = profile_role(profile) if profile is not None else None
            return tuple(sorted((row["id"], self._found(row["id"]).manifest.version, row["package_revision"])
                                for row in self._rows(found).values() if self._in_effect(row, agent_id, known)))
        return self._reading(connection, read, ())

    def on_for(self, agent_id, *, connection=None, role=None) -> tuple[str, ...]:
        """The ids of the extensions in effect for the agent."""
        return tuple(item[0] for item in self.in_effect(agent_id, connection=connection, role=role))

    def is_on(self, ext_id, agent_id, *, connection=None, role=None) -> bool:
        return ext_id in self.on_for(agent_id, connection=connection, role=role)

    def active(self, ext_id, *, connection=None) -> bool:
        """Ready and in effect for at least one agent that exists: background work of the extension may run. An extension
        whose manifest says ``runs: always`` needs no agent: it is active while it is ready and was not refused."""
        rows, agents = self._state(connection, ext_id)
        row = rows.get(ext_id)
        if not (row and row["status"] == "ready"):
            return False
        item = self._installed(ext_id)
        return bool(item is not None and item.manifest.runs == contract.RUNS_ALWAYS) or bool(self._wanted_by(row, agents))

    def revision(self, *, connection) -> int:
        """A number that changes with every status, note or switch change."""
        return connection.execute(f"SELECT coalesce(sum(revision),0)+count(*) FROM {TABLE}").fetchone()[0]

    def package_ids(self) -> frozenset[str]:
        """The layer packages that belong to the extensions found at this start, and to those whose row could not be
        removed: none of them reaches an agent the registry does not put it in effect for. A package of the same name
        that ``sync`` found was not made from the extension is left out."""
        return frozenset(extension_package.package_id(ext_id)
                         for ext_id in (*(item.id for item in self.found), *self._lingering) if ext_id not in self._foreign)

    def package_of(self, ext_id) -> str | None:
        """The layer package of an installed extension, or None when it has none."""
        return self.get(ext_id).package_id if self._installed(ext_id) is not None else None

    def plugin_file(self, ext_id, path) -> bytes | None:
        """A file of an installed extension's package in the agentic layer (the layer copy, not the folder), or None."""
        package = self.package_of(ext_id)
        if self.layer is None or package is None:
            return None
        try:
            resource = self.layer.catalog.read_resource(package, path)
        except (NotFoundError, UnavailableError):
            return None
        if resource["encoding"] == "utf-8":
            return resource["content"].encode("utf-8")
        return base64.b64decode(resource["content"])

    # ----- writes --------------------------------------------------------------------------------------------------

    def set_status(self, ext_id, status, note=None, *, uow):
        """Write the status and its note."""
        if status not in STATUSES:
            raise DomainError("validation_error", f"An extension's status is one of {', '.join(STATUSES)}.")
        row = self._row(uow, ext_id)
        changes = {"status": status, "note": note}
        changes["in_effect_json"] = list(self._effect_of({**row, **changes}, _agents(uow.connection)))
        updated = uow.repository(TABLE).update(ext_id, changes, expected_revision=row["revision"])
        if (updated["status"], updated["note"]) != (row["status"], row["note"]):
            ready_changed = (updated["status"] == "ready") != (row["status"] == "ready")
            affected = self._wanted_by(updated, _agents(uow.connection)) if ready_changed else ()
            self._note(Change(ext_id, "status", None, affected))
        return updated

    def check_switch(self, ext_id, agent_id, on, *, connection) -> str | None:
        """Refuse a switch ``switch`` would refuse, writing nothing; returns the agent's role."""
        if type(on) is not bool:
            raise DomainError("validation_error", "A switch is true or false.")
        item = self._usable(ext_id)
        if ext_id not in self._rows(connection, ext_id):
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        agents = _agents(connection)
        if agent_id not in agents:
            raise DomainError("not_found", f"No agent {agent_id!r} exists.")
        role, allowed = agents[agent_id], item.manifest.agents_allowed
        if on and not allowed:
            raise DomainError("forbidden", f"The extension {ext_id!r} is on for no agent: it runs by itself.")
        if on and role not in allowed:
            raise DomainError("forbidden", f"The extension {ext_id!r} can be switched on only for agents of the role "
                                           f"{_words(allowed)}.")
        return role

    def switch(self, ext_id, agent_id, on, *, uow) -> bool:
        """Record a switch of the extension for one agent; returns whether the extension is now in effect for it.
        Switching on is refused for an agent whose role is not in the manifest's ``agents.allowed``."""
        role = self.check_switch(ext_id, agent_id, on, connection=uow.connection)
        row = self._row(uow, ext_id)
        before = self._in_effect(row, agent_id, role)
        switches = {**row["switches_json"], agent_id: on}
        if switches != row["switches_json"]:
            changes = {"switches_json": switches}
            changes["in_effect_json"] = list(self._effect_of({**row, **changes}, _agents(uow.connection)))
            row = uow.repository(TABLE).update(ext_id, changes, expected_revision=row["revision"])
            changed = self._in_effect(row, agent_id, role) != before
            self._note(Change(ext_id, "switch", agent_id, (agent_id,) if changed else ()))
        return self._in_effect(row, agent_id, role)

    # ----- after a commit ------------------------------------------------------------------------------------------

    def subscribe(self, callback):
        """Call ``callback(changes)`` after a commit that changed an extension, ``changes`` being that commit's ``Change``
        values in order. It runs on the committing thread and must only schedule work. The changes of a unit are kept
        with the unit, so a unit that is rolled back reports nothing."""
        self._subscribers.append(callback)

    def _note(self, change):
        memo = unit_memo()
        if self._subscribers and memo is not None and not getattr(self._pending, "quiet", False):
            memo.setdefault(_MEMO, []).append(change)

    def committed(self):
        """The change feed's commit listener: tell the subscribers what the committed unit changed."""
        memo = unit_memo()
        self._tell(tuple(dict.fromkeys(memo.pop(_MEMO, ()) if memo is not None else ())))

    def _tell(self, changes):
        if not changes:
            return
        for callback in list(self._subscribers):
            try:
                callback(changes)
            except Exception:
                LOGGER.exception("extension_subscriber_failed extensions=%s",
                                 ",".join(dict.fromkeys(change.extension for change in changes)))

    def refuse(self, ext_id, finding):
        """Take the extension out of effect for every agent until the next start, as a layer refusal of ``sync`` does: it
        shows as ``needs_attention`` with ``finding`` as its note. For a fault found while reading (a later edit of its
        layer copy); nothing is written to the store. The sessions it was in effect for are restarted."""
        if self._found(ext_id) is None or ext_id in self._refusals:
            return
        rows, agents = self._state(None, ext_id)
        was = self._effect_of(rows.get(ext_id), agents)
        self._refusals[ext_id] = (finding,)
        LOGGER.warning("extension_refused extension=%s", ext_id)
        self._tell((Change(ext_id, "plugin", None, was),) if was else ())

    # ----- recording at start --------------------------------------------------------------------------------------

    def _refuse_lost_root(self, missing, root) -> None:
        """Raise ``extension_folder_missing`` when the registered extensions without a folder (``missing``) mean the
        downloaded folder ``root`` was lost, not that one extension was removed by hand."""
        if not missing:
            return
        if root is not None and not Path(root).is_dir():
            why = f"The extensions folder {root} is missing"
        elif len(missing) >= 2 and not any(item.delivery == DOWNLOADABLE for item in self.found):
            why = f"The extensions folder {root} is empty"
        else:
            return
        raise DomainError("extension_folder_missing",
                          f"{why}, but these extensions are registered: {', '.join(sorted(missing))}. Nothing was "
                          "removed and the start is refused. Put the extension folders back "
                          "(<instance>/extensions/<id>/ with its extension.yaml).")

    def sync(self, database, layer, root=None):
        """Record what was found, after the store and the agentic layer are open. A fine extension gets its row (status
        ``ready`` when it needs no set-up, else ``not_set_up``) and its plugin part copied, or updated when the folder's
        part differs from the last copy. An extension whose folder is gone loses its row and its package. Layer text is
        committed to the layer's history before it is replaced or removed. A layer copy is then judged as the composer
        judges it (``AgenticView.extension_skills``) and refused when it would be. A package the layer refuses to remove
        leaves its row, shown as ``needs_attention`` until a later start removes it.

        Afterwards the subscribers are told, in one call, of every agent whose extensions in effect changed against what
        each row recorded as in effect (the last process's view): one an extension now is or no longer is in effect for
        (``plugin``), and one it stays in effect for while its package changed (``updated``). The rows then record what
        is in effect now.

        One case stops the start before anything is deleted: ``root`` (the downloaded extensions' folder) is missing, or it
        holds no extension folder at all while two or more registered extensions have none. That is a moved or lost
        folder, not a removal by hand, and starting would delete every such row, package and per-agent switch. A single
        folder gone is a removal by hand and is forgotten as above."""
        self.database, self.layer = database, layer
        self._refusals, self._lingering, self._foreign = {}, {}, set()
        self._recorded = []
        with database.read() as uow:
            rows = self._rows(uow.connection)
        before = {ext_id: (tuple(row["in_effect_json"]), row["package_revision"]) for ext_id, row in rows.items()}
        present = {item.id for item in self.found}
        self._refuse_lost_root(set(rows) - present, root)
        self._pending.quiet = True
        try:
            for ext_id in sorted(set(rows) - present):
                self._remove(ext_id, rows[ext_id])
            for item in self.found:
                if item.fine:
                    self._record(item, rows.get(item.id))
        finally:
            self._pending.quiet = False
        with database.read() as uow:
            after, agents = self._rows(uow.connection), _agents(uow.connection)
        for item in self.found:
            if self._installed(item.id) is not None and (after.get(item.id) or {}).get("package_revision"):
                self._judge(item)
        changes = []
        for ext_id in sorted(set(before) | set(after)):
            was, revision = before.get(ext_id, ((), None))
            row = after.get(ext_id)
            now = self._effect_of(row, agents)
            flipped = tuple(sorted(set(was) ^ set(now)))
            kept = tuple(agent for agent in now if agent in was) if row and row["package_revision"] != revision else ()
            changes += [Change(ext_id, what, None, affected) for what, affected in (("plugin", flipped), ("updated", kept))
                        if affected]
            if row is not None and list(now) != row["in_effect_json"]:
                with database.transaction() as uow:
                    uow.repository(TABLE).update(ext_id, {"in_effect_json": list(now)}, expected_revision=row["revision"])
        self._tell(tuple(changes))

    def _refuse(self, item, finding):
        self._refusals[item.id] = (finding,)
        LOGGER.warning("extension_refused extension=%s", item.id)

    def _judge(self, item):
        """Refuse an extension whose layer copy the readers would refuse, so it is out of effect before any session is
        composed: a skill as the composer reads it (``AgenticView.extension_skills``), and ``hooks.yaml``, ``records.yaml``
        and the set-up guide as the checker's readers read them, with their first finding."""
        read = lambda path: self.plugin_file(item.id, path)  # noqa: E731
        for reader in (contract.read_hooks, contract.read_record_types):
            _, findings = reader(read, extension_id=item.id)
            if findings:
                return self._refuse(item, f"Its plugin part in the agentic layer cannot be used: {findings[0]}")
        if item.manifest is not None and item.manifest.setup_guide is not None:
            _, findings = contract.read_guide(read, item.manifest.setup_guide)
            if findings:
                return self._refuse(item, f"Its plugin part in the agentic layer cannot be used: {findings[0]}")
        if self.view is None:
            return None
        package = extension_package.package_id(item.id)
        selection = {"package_ids": [package], "project_id": None, "work_type": None}
        try:
            _, problem = self.view.extension_skills(package, selection=selection)
        except DomainError as exc:
            problem = None if exc.code == "agentic_revision_conflict" else exc.message
        if problem:
            self._refuse(item, f"A skill of its plugin part in the agentic layer cannot be used: {problem}")
        return None

    def _record(self, item, row):
        manifest = item.manifest
        try:
            snap = extension_package.snapshot(item.folder, manifest)
        except (contract.ContractError, OSError, UnicodeDecodeError, ValueError) as exc:
            return self._refuse(item, f"The plugin part cannot be made into an agentic-layer package: {exc}")
        source = extension_package.digest(snap) if snap else None
        revision = row["package_revision"] if row else None
        if row is None or row["source_digest"] != source:
            try:
                revision = self._copy(manifest, snap, revision)
            except _Refused as exc:
                self._foreign.add(item.id)
                return self._refuse(item, str(exc))
            except AgenticError as exc:
                return self._refuse(item, f"The plugin part could not be copied into the agentic layer: {exc.message}")
        recorded = {"source_digest": source, "package_revision": revision}
        if row is not None and all(row[key] == value for key, value in recorded.items()):
            return None
        with self.database.transaction() as uow:
            if row is None:
                self._recorded.append(item.id)
                uow.repository(TABLE).insert({"id": item.id, "status": "not_set_up", "note": None, "switches_json": {},
                                              "in_effect_json": [], **recorded})
                if manifest.setup_kind == "none":
                    self.set_status(item.id, "ready", uow=uow)
            else:
                uow.repository(TABLE).update(item.id, recorded, expected_revision=row["revision"])
            self._note(Change(item.id, "plugin"))
        return None

    def _attribution(self, reason):
        return {**ATTRIBUTION, "reason": reason}

    def _commit(self, package, message):
        """Commit what changed under the package in the layer, if anything did."""
        from qorqut.agentic.installation import IDENTITY
        prefix = import_dir(package)
        if any(entry["path"].startswith(prefix + "/") for entry in self.layer.history.status()["entries"]):
            self.layer.history.commit(message, paths=[prefix], author=IDENTITY)

    @staticmethod
    def _against_current(call, expected):
        """``call(expected)``; when the package is not at the expected revision, ``call`` again with its current one. Only
        used once the layer text under the package is committed, so nothing is lost by replacing it."""
        try:
            return call(expected)
        except ConflictError as exc:
            conflict = (exc.details.get("conflicts") or [{}])[0]
            current = conflict.get("current_package_revision")
            if conflict.get("reason") not in ("revision_mismatch", "package_exists") or current is None:
                raise
            return call(current)

    def _ours(self, manifest):
        """Whether the layer has the extension's package: False when it has none, True when it has the one made from
        this extension. Refused when the id names a package of anything else."""
        package = extension_package.package_id(manifest.id)
        try:
            resource = self.layer.catalog.read_resource(package, MANIFEST_NAME)
        except NotFoundError:
            return False
        data = load_yaml(resource["content"]) if resource["encoding"] == "utf-8" else None
        if not isinstance(data, dict) or data.get("native") != extension_package.native(manifest):
            raise _Refused(f"The agentic layer already has a package {package!r} that was not made from this extension.")
        return True

    def _copy(self, manifest, snap, expected):
        """Create, update or remove the extension's package; returns the package revision it is left at."""
        package, version = extension_package.package_id(manifest.id), manifest.version
        ours = self._ours(manifest)
        if snap is None:
            if ours:
                self._commit(package, f"Text of extension {manifest.id} before removal of its plugin part")
                self._against_current(lambda revision: self.layer.authoring.remove_package(
                    self._attribution(f"Remove the plugin part of extension {manifest.id}"), package, revision), expected)
                self._commit(package, f"Remove the plugin part of extension {manifest.id}")
            return None
        if not ours:
            message = f"Install extension {manifest.id} {version}"
            self.layer.authoring.import_package(self._attribution(message), package, snap)
        else:
            self._commit(package, f"Text of extension {manifest.id} before update to {version}")
            message = f"Update extension {manifest.id} to {version}"
            self._against_current(lambda revision: self.layer.authoring.import_package(
                self._attribution(message), package, snap, expected_package_revision=revision), expected)
        self._commit(package, message)
        return extension_package.revision(package, snap)

    def _remove(self, ext_id, row):
        package = extension_package.package_id(ext_id)
        if row["package_revision"]:
            try:
                self._commit(package, f"Text of extension {ext_id} before removal")
                try:
                    self._against_current(lambda revision: self.layer.authoring.remove_package(
                        self._attribution(f"Remove extension {ext_id}"), package, revision), row["package_revision"])
                except NotFoundError:
                    pass
                self._commit(package, f"Remove extension {ext_id}")
            except AgenticError as exc:
                # The row stays, so the next start tries again; until then it shows as needing attention.
                self._lingering[ext_id] = ("Its folder is gone, but its plugin part could not be removed from the agentic "
                                           f"layer: {exc.message}")
                LOGGER.warning("extension_not_removed extension=%s", ext_id)
                return
        with self.database.transaction() as uow:
            uow.repository(TABLE).delete(ext_id, expected_revision=row["revision"])
            self._note(Change(ext_id, "plugin"))
