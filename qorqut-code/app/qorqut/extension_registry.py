"""`discover` only reads folders; `ExtensionRegistry.sync` records them."""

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
_MEMO = ("extension_registry", "changes")
ATTRIBUTION = {"actor_id": "system:extensions", "actor_kind": "system"}

# A SemVer pre-release or build suffix (unreleased builds) is not compared.
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:[-+].*)?")
_COMPARISON = re.compile(r"(>=|<=|==|!=|>|<)([0-9]+)\.([0-9]+)\.([0-9]+)")
_OPERATORS = {">=": operator.ge, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">": operator.gt,
              "<": operator.lt}

NO_TABLES = "Its code declares storage(); an extension declares the tables of its own with tables()."
TABLES_CHANGED = "This version changes tables it made earlier, which an update may not do."
TABLE_TAKEN = "It uses {} name that is already taken: {}."
NOT_NAMED = "Its {} {} is not named {}_…"
TABLES_NOT_FIT_ROWS = "This version's changes to its tables do not fit the data already in them."
TABLES_STATEMENT_FAILED = "A change to its tables failed in the database."
TABLES_NOT_COPIED = "Its tables were not made, because the copy of the database that is made first could not be written."
TABLES_FORM = "Its tables are declared in a form Qorqbot cannot record."
TABLES_NOT_MADE = "Its tables could not be made, because Qorqbot does not accept the way they are declared."
TABLES_NOT_MADE_NOW = "Its tables could not be made at this start."
DECLARATION = "invalid_installation"  # refusals caused by the declaration itself
TABLES_AT_NEXT_START = "Its tables are made at Qorqbot's next start; until then it is not loaded."
NOT_LOADED = "Its code could not be loaded: {}."
NEEDS_FAILED = "It needs the extension {!r}, which needs attention."
CODE_FOLDER = "code"
# The Extension members a code part may give today; the others would join the selection before install.
CONTRACT_PARTS = frozenset({"catalog", "install", "services", "setup_handler", "tables", "owner_routes",
                            "policy_rules", "global_discovery_operations", "global_capabilities", "private_signoffs",
                            "signoff_outcomes", "operation_guidance", "error_statuses", "assets", "sources",
                            "mail_accounts", "calendar_providers", "native_connections", "owner_input_sources",
                            "owner_notifications", "reply_notifications"})
# Guards in checking order, as the refusal says them. "Own operations" are the tools of catalog().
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
# (kind, detail) of _loaded; a detail never holds an exception's text.
LOAD_FAULTS = ("other_module", "not_the_extension", "storage", "parts", "routes", "tool_prefix", "tool_twice",
               "setup_tools", "runs_tools", "fault", *(f"member_{name}" for name in MEMBER_RULES))


def extension_roots(paths):
    return ((paths.component("app").parent / "extensions", BUILT_IN), (paths.installed_extensions, DOWNLOADABLE))


def current_platform():
    from qorqut.connectors import host_platform
    return extension_deps.RUNS_IN[extension_deps.HOSTS[host_platform()]]


def app_version(environ=None):
    from qorqut.owner_settings import _payload_version
    root = (os.environ if environ is None else environ).get("QORQUT_FOLDER_ROOT")
    return _payload_version(root) if root and Path(root).is_absolute() else None


def version_numbers(version):
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return tuple(map(int, match.groups())) if match else None


def admits(version, spec):
    numbers = version_numbers(version)
    if numbers is None:
        raise ValueError(f"{version!r} is not an app version")
    spec = spec.replace(" ", "")
    if not contract.SPECIFIER.fullmatch(spec):
        raise ValueError(f"{spec!r} is not a version specifier")
    for part in spec.split(","):
        sign, *wanted = _COMPARISON.fullmatch(part).groups()
        if not _OPERATORS[sign](numbers, tuple(map(int, wanted))):
            return False
    return True


def _words(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def unfit(declared, app_version, platform):
    """Why a manifest or index entry does not run on this platform and app version, or None."""
    if platform not in declared.platforms:
        return f"It runs only on {_words(declared.platforms)}, not on {platform}."
    if version_numbers(app_version) is not None and not admits(app_version, declared.requires_qorqbot):
        return f"It needs Qorqbot {declared.requires_qorqbot}, and this is Qorqbot {app_version}."
    return None


@dataclass(frozen=True)
class Found:
    id: str
    folder: Path
    delivery: str
    manifest: contract.Manifest | None
    findings: tuple[str, ...] = ()
    unsupported: str | None = None

    @property
    def refused(self):
        return bool(self.findings)

    @property
    def fine(self):
        return not self.findings and self.unsupported is None


def discover(paths, *, selected=(), app_version, platform, shipped=None):
    """`shipped()` is asked only when a folder was found."""
    places = [(folder, delivery) for root, delivery in extension_roots(paths) if root.is_dir()
              for folder in sorted(root.iterdir()) if folder.is_dir() and (folder / contract.MANIFEST).is_file()]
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
        if missing := extension_deps.missing_site(folder):
            findings.append(missing)
        found.append(Found(ext_id, folder.resolve(), delivery, manifest, tuple(findings)))
    return _with_unsupported(found, app_version, platform)


def _with_unsupported(found, app_version, platform):
    result, brought = [], {}
    for item in found:
        reason = None
        if not item.refused:
            reason = unfit(item.manifest, app_version, platform)
            # Wheels unpacked at install may no longer fit after an app update.
            if reason is None and extension_deps.site(item.folder).is_dir():
                reason = extension_deps.findings(item.folder, installed=True, other=brought)
        result.append(replace(item, unsupported=reason))
        if reason is None and not item.refused and extension_deps.site(item.folder).is_dir():
            for name, holders in extension_deps.held([item.folder]).items():
                brought.setdefault(name, []).extend(holders)
    manifests = {item.id: item.manifest for item in result if not item.refused and item.manifest is not None}
    graph = {ext_id: [other for other in manifest.requires_extensions if other in manifests]
             for ext_id, manifest in manifests.items()}

    def reach(start):
        seen, pending = set(), [start]
        while pending:
            for other in graph[pending.pop()]:
                if other not in seen:
                    seen.add(other)
                    pending.append(other)
        return seen

    reached = {ext_id: reach(ext_id) for ext_id in graph}
    cycles = {}
    for ext_id in graph:
        component = sorted(other for other in reached[ext_id] if ext_id in reached[other])
        if len(component) > 1:
            cycles[ext_id] = f"It is part of a dependency cycle with {', '.join(map(repr, component))}."
    result = [replace(item, unsupported=cycles[item.id]) if item.id in cycles and not item.refused else item
              for item in result]
    changed = True
    while changed:  # unsupported while a needed one is missing, refused or unsupported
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


@dataclass(frozen=True)
class Loaded:
    """`tables`: the record row of tables to make at this start."""
    extension: object
    entries: tuple
    folder: Path
    tables: dict | None = None
    _imports: _Imports | None = field(default=None, kw_only=True, repr=False, compare=False)


def tables_note(ext_id, exc):
    """From the kind of failure, never its text."""
    from qorqut.bootstrap.agentic_migration import COPY_STEP
    from qorqut.composition import extension_tables as tables
    details = getattr(exc, "details", None) or {}
    if isinstance(exc, OSError) or details.get("step") == COPY_STEP:
        return TABLES_NOT_COPIED
    reason, kind, name = (details.get(key) for key in ("reason", "kind", "name"))
    if reason == tables.CHANGES_MADE:
        return TABLES_CHANGED
    if kind in ("table", "index", "trigger") and isinstance(name, str):
        if reason == tables.TAKEN:
            return TABLE_TAKEN.format({"table": "a table", "index": "an index", "trigger": "a trigger"}[kind], name)
        if reason == tables.NOT_NAMED:
            return NOT_NAMED.format(kind, name, ext_id)
    return {DECLARATION: TABLES_NOT_MADE, "tables_do_not_fit_rows": TABLES_NOT_FIT_ROWS,
            "tables_statement_failed": TABLES_STATEMENT_FAILED}.get(getattr(exc, "code", None), TABLES_NOT_MADE_NOW)


def tables_refused(ext_id, exc, *, logger=LOGGER, event="extension_tables_refused"):
    logger.warning("%s extension=%s code=%s error=%s detail=%s", event, ext_id,
                   getattr(exc, "code", None) or "os_error", type(exc).__name__,
                   exc.message if isinstance(exc, DomainError) else "")
    return tables_note(ext_id, exc)


def declared_tables(item, extension, recorded):
    """(row of new tables | None, finding | None)."""
    from qorqut.composition.extension_tables import ADDS, judge
    try:
        declared = tuple(extension.tables())
    except Exception as fault:
        return None, NOT_LOADED.format(type(fault).__name__)
    try:
        verdict, row = judge(item.id, item.manifest.version, declared, recorded)
    except DomainError as refusal:
        return None, tables_refused(item.id, refusal)
    return (row if verdict == ADDS else None), None


# Import tracking: a refused or unloaded code part leaves sys.path and sys.modules as they were.

def _import_folders(code):
    site = extension_deps.site(Path(code).parent)
    return [code, site] if site.is_dir() else [code]


_MISSING = object()


def _module_namespace(module):
    """Without invoking a lazy module's attribute hooks."""
    try:
        return object.__getattribute__(module, "__dict__")
    except Exception:
        return {}


def _import_state():
    state = {}
    for name, module in sys.modules.copy().items():
        namespace = _module_namespace(module)
        state[name] = (module, namespace.copy()) if "__path__" in namespace else None
    return state


def _module_locations(module):
    namespace = _module_namespace(module)
    try:
        yield getattr(namespace.get("__spec__"), "origin", None) or namespace.get("__file__")
    except Exception:
        yield namespace.get("__file__")
    locations = namespace.get("__path__")
    try:
        yield from locations or ()
    except Exception:
        # A vanished parent stops a _NamespacePath from refreshing; _path holds the last known places.
        try:
            yield from getattr(locations, "_path", None) or ()
        except Exception:
            return


def _is_under(place, roots):
    try:
        if not place:
            return False
        path = Path(place)
        if path not in roots:
            path = path.resolve()
        return any(path.is_relative_to(root) for root in roots)
    except Exception:
        return False


def _local_modules(roots, before=()):
    return {name: module for name, module in sys.modules.copy().items()
            if name not in before and any(_is_under(place, roots) for place in _module_locations(module))}


def _namespace_spec(module):
    spec = _module_namespace(module).get("__spec__")
    return spec if isinstance(spec, ModuleSpec) and isinstance(spec.loader, NamespaceLoader) else None


@dataclass(frozen=True)
class _Imported:
    """One added module and the parent binding it displaced."""
    name: str
    module: object
    package: object | None
    previous: object

    def discard(self, children):
        parent, _, child = self.name.rpartition(".")
        if sys.modules.get(self.name) is self.module:
            spec = _namespace_spec(self.module)
            if spec is not None:
                # Another importer may own a child: keep the namespace until its last child goes.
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

    def __init__(self, code):
        folders = _import_folders(code)
        self.entries = tuple(map(str, folders))
        self.roots = tuple(folder.resolve() for folder in folders)
        self.modules = []

    def remember(self, before):
        added = _local_modules(self.roots, before)
        for name, module in added.items():
            parent, _, child = name.rpartition(".")
            package, previous = before.get(parent), _MISSING
            if package is not None:
                package, namespace = package
                previous = namespace.get(child, _MISSING)
            elif _namespace_spec(added.get(parent)) is not None:  # a new namespace can outlive this child
                package = added[parent]
            self.modules.append(_Imported(name, module, package, previous))

    def discard(self):
        if not self.modules:
            return
        children = Counter(name.rpartition(".")[0] for name in sys.modules.copy() if isinstance(name, str))
        for added in reversed(self.modules):  # a re-import unwinds before the first copy
            added.discard(children)


def _forget(code, imports=None):
    """Without `imports`, unloads everything under the folder."""
    if imports is None:
        folders = [Path(code), extension_deps.site(Path(code).parent)]
        modules = _local_modules(tuple(folder.resolve() for folder in folders))
        for entry in map(str, folders):
            if entry in sys.path:
                del sys.path[len(sys.path) - 1 - sys.path[::-1].index(entry)]
        for name, module in modules.items():
            if sys.modules.get(name) is module:
                del sys.modules[name]
    else:
        for entry in imports.entries:  # an equal entry may belong to another load
            for index, current in enumerate(sys.path):
                if current is entry:
                    del sys.path[index]
                    break
        imports.discard()
    importlib.invalidate_caches()



def _own(made, name, member):
    value = getattr(made, name, None)
    return not (getattr(value, "__func__", None) is member and getattr(value, "__self__", None) is made)


def _unused_parts(made):
    from qorqut.extensions import Extension
    return sorted(name for name, member in vars(Extension).items()
                  if callable(member) and not name.startswith("_") and name not in CONTRACT_PARTS | {"storage"}
                  and _own(made, name, member))


def load_finding(kind, ext_id, detail=None):
    if kind == "storage":
        return NO_TABLES
    if kind == "parts":
        return NOT_YET.format(", ".join(detail))
    if kind.startswith("member_"):
        member = kind.removeprefix("member_")
        return MEMBER.format(member, MEMBER_RULES[member])
    return NOT_LOADED.format({
        "other_module": f"the module {detail!r} is not the one in its code folder",
        "not_the_extension": f"its factory does not make the extension {ext_id!r}",
        "routes": f"its owner routes must be GET or POST routes under 'root/extensions/{ext_id}', each segment a name",
        "tool_prefix": f"its tool names must start with {ext_id + '_'!r}",
        "tool_twice": "it declares a tool twice",
        "setup_tools": "every tool its `setup.tools` names must be a tool it declares",
        "runs_tools": "its manifest says it runs always, so it may declare no tool",
        "fault": detail}[kind])


def _routes_fit(made, ext_id):
    from qorqut.extensions import OwnerRoute

    def fits(route):
        if not isinstance(route, OwnerRoute) or route.method not in ROUTE_METHODS or not callable(route.handler):
            return False
        path = route.path
        return (isinstance(path, (tuple, list)) and tuple(path)[:3] == ("root", "extensions", ext_id)
                and all(isinstance(part, str) and part for part in path))

    try:
        return all(map(fits, tuple(made.owner_routes())))
    except TypeError:
        return False


def _named(name, ext_id, joiners="_"):
    return isinstance(name, str) and (name == ext_id or name.startswith(tuple(ext_id + joiner for joiner in joiners)))


def _fits(check, make):
    """An unreadable shape does not fit; other faults are raised."""
    try:
        return bool(check(make()))
    except (TypeError, AttributeError, ValueError):
        return False


def _reply_tables_fit(made, ext_id, others=()):
    declared = getattr(made, "reply_notification_tables", None)
    try:
        names = () if declared is None else tuple(declared)
    except TypeError:
        return False
    return all(isinstance(name, str) and (_named(name, ext_id)
                                          or not any(name.startswith(other + "_") for other in others))
               for name in names)


def _broken_member(made, folder, own, ext_id, others=()):
    from qorqut.agents.models import GLOBAL_CAPABILITIES
    from qorqut.extensions import (OWNER_INPUT_SOURCE_METHODS, SOURCE_KEY, Assets, CalendarProvider,
                                   NativeConnection, SourceHandler)

    def operation_map(value):
        return isinstance(value, Mapping) and all(key in own and callable(item) for key, item in value.items())

    def every(kind, check):
        return lambda value: all(isinstance(item, kind) and check(item) for item in tuple(value))

    def capabilities(value):
        names = tuple(value)
        return (all(isinstance(name, str) and SOURCE_KEY.fullmatch(name) and name not in GLOBAL_CAPABILITIES
                    for name in names) and len(set(names)) == len(names))

    checks = {
        "policy_rules": operation_map,
        "global_discovery_operations": every(str, lambda name: name in own),
        "global_capabilities": capabilities,
        "private_signoffs": operation_map,
        "signoff_outcomes": operation_map,
        "operation_guidance": operation_map,
        "error_statuses": lambda value: isinstance(value, Mapping) and all(
            isinstance(code, str) and len(code) > len(ext_id) + 1 and code.startswith(ext_id + "_")
            and type(status) is int and 400 <= status <= 599 for code, status in value.items()),
        "assets": lambda value: value is None or (
            isinstance(value, Assets) and value.directory.resolve().is_relative_to(folder.resolve())),
        "sources": every(SourceHandler, lambda handler: _named(handler.source, ext_id)
                         and (handler.item_type is None or _named(handler.item_type, ext_id))),
        "calendar_providers": every(CalendarProvider, lambda provider: _named(provider.name, ext_id) and (
            provider.sends_invitations is None or type(provider.sends_invitations) is bool)),
        "native_connections": every(NativeConnection, lambda connection: _named(connection.name, ext_id, "-_")
                                    and _named(connection.server, ext_id, "-_")),
        "owner_input_sources": lambda value: isinstance(value, Mapping) and all(
            isinstance(name, str) and _named(name, ext_id)
            and all(callable(getattr(source, method, None)) for method in OWNER_INPUT_SOURCE_METHODS)
            for name, source in value.items()),
        "owner_notifications": lambda value: value is None or callable(getattr(value, "publish", None)),
    }
    for name in MEMBER_RULES:
        # mail_accounts and "only one owner transport" are judged against the others by _clash.
        if name == "reply_notifications":
            if not _reply_tables_fit(made, ext_id, others):
                return name
        elif name in checks and not _fits(checks[name], getattr(made, name)):
            return name
    return None


def _account_ids(accounts):
    from qorqut.mail_engine.client import account_id_for
    return [account.get("account_id") or account_id_for(account.get("address", "")) for account in accounts
            if isinstance(account, Mapping)]


def _clash(extension, others):
    if extension.owner_notifications() is not None and any(
            other.owner_notifications() is not None for other in others.extensions):
        return "owner_notifications"
    if set(extension.global_capabilities()) & others.global_capabilities:
        return "global_capabilities"
    try:
        ids = _account_ids(tuple(extension.mail_accounts()))
        taken = set(_account_ids(others.mail_accounts())) if ids else set()
    except Exception:
        return None
    return "mail_accounts" if len(set(ids)) != len(ids) or set(ids) & taken else None


def _loaded(item, others=()):
    """(Loaded, None), or (None, (kind, detail)) with sys.path and sys.modules restored."""
    from qorqut.extensions import Extension
    code = item.folder / CODE_FOLDER
    module_name, _, attribute = item.manifest.factory.partition(":")
    imports = _Imports(code)
    # code/ after the app's packages and before any deps/site, so no wheel takes another extension's package name.
    sites = [index for index, entry in enumerate(sys.path) if extension_deps.is_site(entry)]
    before = _import_state()
    sys.path.insert(sites[0] if sites else len(sys.path), imports.entries[0])
    sys.path.extend(imports.entries[1:])

    def judge():
        nonlocal made, entries
        module = importlib.import_module(module_name)
        if not Path(getattr(module, "__file__", None) or "").resolve().is_relative_to(code):
            return "other_module", module_name
        made = getattr(module, attribute)()
        if not isinstance(made, Extension) or made.id != item.id:
            return "not_the_extension", None
        if _own(made, "storage", Extension.storage):
            return "storage", None
        if _unused_parts(made):
            return "parts", _unused_parts(made)
        if not _routes_fit(made, item.id):
            return "routes", None
        entries = tuple(entry for contribution in made.catalog() for entry in contribution.entries)
        names = [entry.name for entry in entries]
        if not all(isinstance(name, str) and name.startswith(item.id + "_") for name in names):
            return "tool_prefix", None
        if len(set(names)) != len(names):
            return "tool_twice", None
        if not set(item.manifest.setup_tools) <= set(names):
            return "setup_tools", None
        if item.manifest.runs == contract.RUNS_ALWAYS and names:
            return "runs_tools", None
        broken = _broken_member(made, item.folder, set(names), item.id, others)
        return None if broken is None else (f"member_{broken}", None)

    made, entries = None, ()
    try:
        problem = judge()
    except Exception as fault:
        problem = ("fault", type(fault).__name__)
    imports.remember(before)
    if problem is not None:
        _forget(code, imports)
        return None, problem
    return Loaded(made, entries, code, _imports=imports), None


def failed_dependents(found, refused):
    """{id: first blocked requirement} of fine folders."""
    refused = set(refused)
    blocked, size = set(refused), -1
    needing = [item for item in found if item.fine and item.manifest is not None]
    while size != len(blocked):
        size = len(blocked)
        blocked.update(item.id for item in needing if blocked.intersection(item.manifest.requires_extensions))
    return {item.id: next(other for other in item.manifest.requires_extensions if other in blocked)
            for item in needing if item.id in blocked and item.id not in refused}


def load_code(found, selection, *, recorded=()):
    """(found, selection, {id: Loaded}); installs nothing."""
    from qorqut.extensions import ExtensionSet
    checked, loaded, chosen, refused = [], {}, selection, set()
    others = frozenset(other.id for other in found) | frozenset(selection.ids)
    for item in found:
        if not item.fine or item.manifest.factory is None:
            checked.append(item)
            continue
        made, problem = _loaded(item, others - {item.id})
        if made is None:
            problem = load_finding(problem[0], item.id, problem[1])
        else:
            before = _import_state()
            row, problem = declared_tables(item, made.extension, recorded)
            if problem is None and (clash := _clash(made.extension, chosen)) is not None:
                problem = load_finding(f"member_{clash}", item.id)
            if problem is None:
                try:
                    chosen = ExtensionSet((*chosen.extensions, made.extension))
                except Exception as refusal:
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
    return tuple(checked), chosen if loaded else selection, loaded


def unload(found, selection, loaded, ext_id, finding):
    from qorqut.extensions import ExtensionSet
    made = loaded.get(ext_id)
    if made is not None:
        _forget(made.folder, made._imports)
        selection = ExtensionSet(tuple(extension for extension in selection.extensions if extension.id != ext_id))
    LOGGER.warning("extension_not_loaded extension=%s", ext_id)
    found = tuple(replace(item, findings=(*item.findings, finding)) if item.id == ext_id else item for item in found)
    return found, selection, {key: value for key, value in loaded.items() if key != ext_id}


class _Collecting:

    def __init__(self, operations):
        self.descriptors, self._operations = [], operations

    def register(self, descriptor):
        self.descriptors.append(descriptor)

    def __getattr__(self, name):
        return getattr(self._operations, name)


class _InstallView:

    def __init__(self, runtime, registry):
        object.__setattr__(self, "_runtime", runtime)
        object.__setattr__(self, "registry", registry)

    def __getattr__(self, name):
        return getattr(self._runtime, name)


def install_code(runtime, extensions, operations):
    """Providers first; an extension's tools are registered only when all of them pass."""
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
        collected, problem, core = _Collecting(operations), None, names()
        before = _import_state() if item._imports is not None else None
        try:
            made = item.extension
            made.install(_InstallView(runtime, collected))
            declared = {entry.name for entry in item.entries}
            registered = sorted(str(descriptor.name) for descriptor in collected.descriptors)
            aliases = [alias for descriptor in collected.descriptors for alias in descriptor.aliases]
            hooks = {"capabilities": tuple(made.global_capabilities()), "policy_rules": dict(made.policy_rules()),
                     "operation_guidance": dict(made.operation_guidance()),
                     "global_discovery": tuple(made.global_discovery_operations())}
        except Exception as fault:
            problem = NOT_LOADED.format(type(fault).__name__)
        # install() can still reach the real registry some other way.
        stray = names() - core
        if problem is None:
            if stray:
                problem = "it registers tools outside its install"
            elif registered != sorted(declared):
                problem = "the tools it registers are not the tools it declares"
            elif not all(isinstance(alias, str) and alias.startswith(ext_id + "_") for alias in aliases):
                problem = f"its tool names must start with {ext_id + '_'!r}"
            elif (declared | set(aliases)) & core or any(operations.known(alias) for alias in aliases):
                problem = "it declares a tool Qorqbot already has"
            else:
                try:
                    scratch = OperationRegistry(item.entries)
                    for descriptor in collected.descriptors:
                        scratch.register(descriptor)
                except Exception as fault:
                    problem = type(fault).__name__
            if problem is not None:
                problem = NOT_LOADED.format(problem)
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
        add_extension_hooks(operations, **hooks)


# As the owner's agents list shows them: retired and switched-off agents are left out.
_AGENTS = "SELECT agent_id, profile_json FROM agent_profiles WHERE status='active' ORDER BY agent_id"


def _agents(connection):
    return {row["agent_id"]: profile_role(row) for row in connection.execute(_AGENTS)}


def _role_of(connection, agent_id, role):
    if role is not None:
        return role
    profile = connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    return profile_role(profile) if profile is not None else None


def _wanted(manifest, switches, agent_id, role):
    if role not in manifest.agents_allowed:
        return False
    switch = switches.get(agent_id)
    return switch if switch is not None else role in manifest.agents_on_after_setup


@dataclass(frozen=True)
class InstalledExtension:
    """`agents`: those in effect, or that would be once ready."""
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
    """`affected`: agents whose set in effect changed."""
    extension: str
    what: str
    agent_id: str | None = None
    affected: tuple[str, ...] = ()


class _Refused(Exception):
    pass


class ExtensionRegistry:
    """Reads use `connection` when given; writes use the caller's `uow`."""

    def __init__(self, found, *, changes=None, code=None, offered=()):
        self.found = tuple(found)
        self.offered = tuple(offered)
        self.code = dict(code or {})
        self.loaded = frozenset(self.code)
        self._operations = {entry.name: ext_id for ext_id, item in self.code.items() for entry in item.entries}
        self._unloaded: dict[str, str] = {}
        self._registered: dict[str, set] = {}  # names each code part has on the operation registry
        self.database = None
        self.layer = None
        self.view = None
        self._refusals: dict[str, tuple[str, ...]] = {}
        self._lingering: dict[str, str] = {}
        self._foreign: set[str] = set()  # ids naming a layer package not made from them
        self._recorded: list[str] = []
        self._subscribers = []
        self._pending = threading.local()
        if changes is not None:
            changes.add_commit_listener(self.committed)

    def in_use(self):
        return bool(self.found or self._lingering or self.offered)

    def routes_tools(self):
        return bool(self._operations)

    def extension_of(self, operation):
        return self._operations.get(operation)

    def open_setup_tools(self, agent_id, *, connection=None, role=None):
        def read(found):
            known, rows, names = _role_of(found, agent_id, role), self._rows(found), set()
            for ext_id in self.code:
                item = self._installed(ext_id)
                if (item is None or item.unsupported or not item.manifest.setup_tools
                        or known not in item.manifest.agents_allowed):
                    continue
                if ext_id not in rows or rows[ext_id]["switches_json"].get(agent_id) is not False:
                    names.update(item.manifest.setup_tools)
            return frozenset(names)
        return self._reading(connection, read, frozenset())

    def contributes(self, ext_id):
        return ext_id not in self.loaded or self.get(ext_id).status == "ready"

    def setup_handler(self, ext_id):
        item = self.code.get(ext_id)
        return item.extension.setup_handler() if item is not None else None

    def recorded_now(self):
        return tuple(self._recorded)

    def refuse_code(self, ext_id, finding, *, stray=()):
        """Registered and `stray` names stay routed to it: the operation registry cannot drop one."""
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

    def _findings(self, item):
        unloaded = (self._unloaded[item.id],) if item.id in self._unloaded else ()
        return item.findings + unloaded + self._refusals.get(item.id, ())

    def _installed(self, ext_id):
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

    @staticmethod
    def _rows(connection, ext_id=None):
        where, values = ("", ()) if ext_id is None else (" WHERE id=?", (ext_id,))
        return {row["id"]: decode_row(row)
                for row in connection.execute(f"SELECT * FROM {TABLE}{where}", values)}

    def _reading(self, connection, read, empty):
        if connection is not None:
            return read(connection)
        if self.database is None:
            return empty
        with self.database.read() as uow:
            return read(uow.connection)

    def _state(self, connection, ext_id=None):
        return self._reading(connection, lambda found: (self._rows(found, ext_id), _agents(found)), ({}, {}))

    def _row(self, uow, ext_id):
        row = self._rows(uow.connection, ext_id).get(ext_id)
        if row is None:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        return row

    def _wanted_by(self, row, agents):
        item = self._installed(row["id"])
        if item is None:
            return ()
        return tuple(agent for agent, role in agents.items()
                     if _wanted(item.manifest, row["switches_json"], agent, role))

    def _in_effect(self, row, agent_id, role):
        item = self._installed(row["id"])
        return bool(item is not None and row["status"] == "ready"
                    and _wanted(item.manifest, row["switches_json"], agent_id, role))

    def _effect_of(self, row, agents):
        return self._wanted_by(row, agents) if row is not None and row["status"] == "ready" else ()

    def _entry(self, item, row, agents):
        findings, manifest = self._findings(item), item.manifest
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
            item.id, item.folder, item.delivery, manifest, manifest.version if manifest else None, status, note, wanted,
            findings, extension_package.package_id(item.id) if row is not None and row["package_revision"] else None,
            manifest.name if manifest else None, manifest.summary if manifest else None, tuple(sorted(roles)))

    def _gone(self, ext_id, row):
        note = self._lingering[ext_id]
        return InstalledExtension(ext_id, None, None, None, None, "needs_attention", note, (), (note,),
                                  extension_package.package_id(ext_id) if row and row["package_revision"] else None)

    def list(self, *, connection=None):
        """Only list shows index entries (`offered`)."""
        rows, agents = self._state(connection)
        return ([self._entry(item, rows.get(item.id), agents) for item in self.found]
                + [self._gone(ext_id, rows.get(ext_id)) for ext_id in sorted(self._lingering)]
                + [entry for entry in self.offered if entry.id not in self._lingering])

    def get(self, ext_id, *, connection=None):
        item = self._found(ext_id)
        if item is None and ext_id not in self._lingering:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        rows, agents = self._state(connection, ext_id)
        return self._gone(ext_id, rows.get(ext_id)) if item is None else self._entry(item, rows.get(ext_id), agents)

    def in_effect(self, agent_id, *, connection=None, role=None):
        """(id, version, package revision), by id."""
        def read(found):
            known = _role_of(found, agent_id, role)
            return tuple(sorted((row["id"], self._found(row["id"]).manifest.version, row["package_revision"])
                                for row in self._rows(found).values() if self._in_effect(row, agent_id, known)))
        return self._reading(connection, read, ())

    def on_for(self, agent_id, *, connection=None, role=None):
        return tuple(item[0] for item in self.in_effect(agent_id, connection=connection, role=role))

    def is_on(self, ext_id, agent_id, *, connection=None, role=None):
        return ext_id in self.on_for(agent_id, connection=connection, role=role)

    def active(self, ext_id, *, connection=None):
        rows, agents = self._state(connection, ext_id)
        row = rows.get(ext_id)
        if not (row and row["status"] == "ready"):
            return False
        item = self._installed(ext_id)
        return bool(item is not None and item.manifest.runs == contract.RUNS_ALWAYS) or bool(
            self._wanted_by(row, agents))

    def revision(self, *, connection):
        return connection.execute(f"SELECT coalesce(sum(revision),0)+count(*) FROM {TABLE}").fetchone()[0]

    def package_ids(self):
        return frozenset(extension_package.package_id(ext_id)
                         for ext_id in (*(item.id for item in self.found), *self._lingering)
                         if ext_id not in self._foreign)

    def package_of(self, ext_id):
        return self.get(ext_id).package_id if self._installed(ext_id) is not None else None

    def plugin_file(self, ext_id, path):
        package = self.package_of(ext_id)
        if self.layer is None or package is None:
            return None
        try:
            resource = self.layer.catalog.read_resource(package, path)
        except (NotFoundError, UnavailableError):
            return None
        content = resource["content"]
        return content.encode("utf-8") if resource["encoding"] == "utf-8" else base64.b64decode(content)

    def _write(self, uow, row, changes):
        changes["in_effect_json"] = list(self._effect_of({**row, **changes}, _agents(uow.connection)))
        return uow.repository(TABLE).update(row["id"], changes, expected_revision=row["revision"])

    def set_status(self, ext_id, status, note=None, *, uow):
        if status not in STATUSES:
            raise DomainError("validation_error", f"An extension's status is one of {', '.join(STATUSES)}.")
        row = self._row(uow, ext_id)
        updated = self._write(uow, row, {"status": status, "note": note})
        if (updated["status"], updated["note"]) != (row["status"], row["note"]):
            ready_changed = (updated["status"] == "ready") != (row["status"] == "ready")
            affected = self._wanted_by(updated, _agents(uow.connection)) if ready_changed else ()
            self._note(Change(ext_id, "status", None, affected))
        return updated

    def check_switch(self, ext_id, agent_id, on, *, connection):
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

    def switch(self, ext_id, agent_id, on, *, uow):
        role = self.check_switch(ext_id, agent_id, on, connection=uow.connection)
        row = self._row(uow, ext_id)
        before = self._in_effect(row, agent_id, role)
        switches = {**row["switches_json"], agent_id: on}
        if switches != row["switches_json"]:
            row = self._write(uow, row, {"switches_json": switches})
            changed = self._in_effect(row, agent_id, role) != before
            self._note(Change(ext_id, "switch", agent_id, (agent_id,) if changed else ()))
        return self._in_effect(row, agent_id, role)

    def subscribe(self, callback):
        """Callbacks run on the committing thread and must only schedule."""
        self._subscribers.append(callback)

    def _note(self, change):
        memo = unit_memo()
        if self._subscribers and memo is not None and not getattr(self._pending, "quiet", False):
            memo.setdefault(_MEMO, []).append(change)

    def committed(self):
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

    def _refuse(self, ext_id, finding):
        self._refusals[ext_id] = (finding,)
        LOGGER.warning("extension_refused extension=%s", ext_id)

    def refuse(self, ext_id, finding):
        """Until the next start; nothing is stored."""
        if self._found(ext_id) is None or ext_id in self._refusals:
            return
        rows, agents = self._state(None, ext_id)
        was = self._effect_of(rows.get(ext_id), agents)
        self._refuse(ext_id, finding)
        self._tell((Change(ext_id, "plugin", None, was),) if was else ())

    def _refuse_lost_root(self, missing, root):
        """A lost downloads folder must not delete rows, packages and switches."""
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
        """`root` is the downloaded extensions' folder."""
        self.database, self.layer = database, layer
        self._refusals, self._lingering, self._foreign, self._recorded = {}, {}, set(), []
        with database.read() as uow:
            rows = self._rows(uow.connection)
        before = {ext_id: (tuple(row["in_effect_json"]), row["package_revision"]) for ext_id, row in rows.items()}
        gone = set(rows) - {item.id for item in self.found}
        self._refuse_lost_root(gone, root)
        self._pending.quiet = True
        try:
            for ext_id in sorted(gone):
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
            changes += [Change(ext_id, what, None, affected)
                        for what, affected in (("plugin", flipped), ("updated", kept)) if affected]
            if row is not None and list(now) != row["in_effect_json"]:
                with database.transaction() as uow:
                    uow.repository(TABLE).update(ext_id, {"in_effect_json": list(now)}, expected_revision=row["revision"])
        self._tell(tuple(changes))

    def _judge(self, item):
        def read(path):
            return self.plugin_file(item.id, path)

        def unusable(findings):
            if findings:
                self._refuse(item.id, f"Its plugin part in the agentic layer cannot be used: {findings[0]}")
            return findings

        for reader in (contract.read_hooks, contract.read_record_types):
            if unusable(reader(read, extension_id=item.id)[1]):
                return
        if item.manifest is not None and item.manifest.setup_guide is not None:
            if unusable(contract.read_guide(read, item.manifest.setup_guide)[1]):
                return
        if self.view is None:
            return
        package = extension_package.package_id(item.id)
        selection = {"package_ids": [package], "project_id": None, "work_type": None}
        try:
            _, problem = self.view.extension_skills(package, selection=selection)
        except DomainError as exc:
            problem = None if exc.code == "agentic_revision_conflict" else exc.message
        if problem:
            self._refuse(item.id, f"A skill of its plugin part in the agentic layer cannot be used: {problem}")

    def _record(self, item, row):
        manifest = item.manifest
        try:
            snap = extension_package.snapshot(item.folder, manifest)
        except (contract.ContractError, OSError, UnicodeDecodeError, ValueError) as exc:
            return self._refuse(item.id, f"The plugin part cannot be made into an agentic-layer package: {exc}")
        source = extension_package.digest(snap) if snap else None
        revision = row["package_revision"] if row else None
        if row is None or row["source_digest"] != source:
            try:
                revision = self._copy(manifest, snap, revision)
            except _Refused as exc:
                self._foreign.add(item.id)
                return self._refuse(item.id, str(exc))
            except AgenticError as exc:
                return self._refuse(item.id,
                                    f"The plugin part could not be copied into the agentic layer: {exc.message}")
        recorded = {"source_digest": source, "package_revision": revision}
        if row is not None and all(row[key] == value for key, value in recorded.items()):
            return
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

    def _commit(self, package, message):
        from qorqut.agentic.installation import IDENTITY
        prefix = import_dir(package)
        if any(entry["path"].startswith(prefix + "/") for entry in self.layer.history.status()["entries"]):
            self.layer.history.commit(message, paths=[prefix], author=IDENTITY)

    @staticmethod
    def _against_current(call, expected):
        """Only after the text is committed, so replacing loses nothing."""
        try:
            return call(expected)
        except ConflictError as exc:
            conflict = (exc.details.get("conflicts") or [{}])[0]
            current = conflict.get("current_package_revision")
            if conflict.get("reason") not in ("revision_mismatch", "package_exists") or current is None:
                raise
            return call(current)

    def _remove_package(self, package, reason, expected):
        self._against_current(lambda revision: self.layer.authoring.remove_package(
            {**ATTRIBUTION, "reason": reason}, package, revision), expected)

    def _ours(self, manifest):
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
        package, version = extension_package.package_id(manifest.id), manifest.version
        ours = self._ours(manifest)
        if snap is None:
            if ours:
                self._commit(package, f"Text of extension {manifest.id} before removal of its plugin part")
                message = f"Remove the plugin part of extension {manifest.id}"
                self._remove_package(package, message, expected)
                self._commit(package, message)
            return None
        if not ours:
            message = f"Install extension {manifest.id} {version}"
            self.layer.authoring.import_package({**ATTRIBUTION, "reason": message}, package, snap)
        else:
            self._commit(package, f"Text of extension {manifest.id} before update to {version}")
            message = f"Update extension {manifest.id} to {version}"
            self._against_current(lambda revision: self.layer.authoring.import_package(
                {**ATTRIBUTION, "reason": message}, package, snap, expected_package_revision=revision), expected)
        self._commit(package, message)
        return extension_package.revision(package, snap)

    def _remove(self, ext_id, row):
        package = extension_package.package_id(ext_id)
        if row["package_revision"]:
            try:
                self._commit(package, f"Text of extension {ext_id} before removal")
                try:
                    self._remove_package(package, f"Remove extension {ext_id}", row["package_revision"])
                except NotFoundError:
                    pass
                self._commit(package, f"Remove extension {ext_id}")
            except AgenticError as exc:
                self._lingering[ext_id] = ("Its folder is gone, but its plugin part could not be removed from the agentic "
                                           f"layer: {exc.message}")
                LOGGER.warning("extension_not_removed extension=%s", ext_id)
                return
        with self.database.transaction() as uow:
            uow.repository(TABLE).delete(ext_id, expected_revision=row["revision"])
            self._note(Change(ext_id, "plugin"))
