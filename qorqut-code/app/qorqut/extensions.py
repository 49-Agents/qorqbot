"""Selection and composition of installed extensions."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import importlib
import logging
from pathlib import Path
import re
from types import MappingProxyType
from typing import Protocol

from qorqut_operations.contracts import DomainError, PolicyDecision

LOGGER = logging.getLogger(__name__)

OWNER_SENDS_REFUSAL = ("Only Ordubashy proposes an email, a message or a calendar invitation to other people. Send him one "
                       "message (agents_message_send) with the Task, who it goes to, what it answers and the text you "
                       "suggest; he prepares the Signoff.")

EXTENSION_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FACTORY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*):([A-Za-z_][A-Za-z0-9_]*)$")
SOURCE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
BUILT_IN_MAIL_SOURCE = "mail_engine"  # reserved: the host's own arrival source
OWNER_INPUT_SOURCE_METHODS = ("association", "references", "authorize", "reconcile", "record", "evidence",
                              "owner_predicate")
ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SETUP_STATES = frozenset({"not_set_up", "setting_up", "ready", "needs_attention"})
SETUP_STARTERS = frozenset({"owner", "ordubashy"})


def owner_sends_decision(role_id):
    if role_id != "ordubashy":
        return PolicyDecision("deny", "owner_sends_ordubashy_only", {"refusal": OWNER_SENDS_REFUSAL})


def _invalid(message, **details):
    return DomainError("invalid_installation", message, details=details or None)


def _require(condition, message):
    if not condition:
        raise _invalid(message)


def _key(value):
    return isinstance(value, str) and SOURCE_KEY.fullmatch(value)


def _dashed_key(value):
    return isinstance(value, str) and _key(value.replace("-", "_"))


@dataclass(frozen=True)
class SourceHandler:
    """Handlers of one inbox source table; a source without a handler stays invisible.

    row(uow, project, identity); targets(uow, data, project, actor) -> (table, record, actor, event_type, recipients)
    tuples; subscription_visible(service, ctx, identity, project, uow); event_visible(service, ctx, row, uow);
    pointer = (item field, callable(ctx, row, uow)); reference(inbox, ctx, item, project, uow)."""

    source: str
    item_type: str | None = None
    subscribable: bool = False
    row: Callable | None = None
    targets: Callable | None = None
    subscription_visible: Callable | None = None
    event_visible: Callable | None = None
    pointer: tuple | None = None
    reference: Callable | None = None

    def __post_init__(self):
        _require(_key(self.source), "A source handler needs an exact lowercase source key")
        _require(self.item_type is None or _key(self.item_type), "A source handler item type is a lowercase name")
        for name in ("row", "targets", "subscription_visible", "event_visible", "reference"):
            value = getattr(self, name)
            _require(value is None or callable(value), f"Source handler {name} must be callable")
        pointer = self.pointer
        _require(pointer is None or (isinstance(pointer, tuple) and len(pointer) == 2 and isinstance(pointer[0], str)
                                     and callable(pointer[1])), "A source handler pointer is (field name, callable)")


class SourceHandlers:
    def __init__(self, handlers=()):
        by_source, by_type = {}, {}
        for handler in handlers:
            _require(isinstance(handler, SourceHandler), "Only SourceHandler values can be registered")
            if handler.source in by_source:
                raise _invalid(f"Duplicate source handler: {handler.source}")
            if handler.item_type is not None:
                if handler.item_type in by_type:
                    raise _invalid(f"Duplicate typed reference: {handler.item_type}")
                by_type[handler.item_type] = handler
            by_source[handler.source] = handler
        self._by_source = MappingProxyType(by_source)
        self._by_type = MappingProxyType(by_type)

    def get(self, source):
        return self._by_source.get(source)

    def for_type(self, item_type):
        return self._by_type.get(item_type)

    @property
    def sources(self):
        return tuple(self._by_source)

    @property
    def subscribable(self):
        return tuple(key for key, handler in self._by_source.items() if handler.subscribable)

    @property
    def item_types(self):
        return {key: handler.item_type for key, handler in self._by_source.items() if handler.item_type}

    def __bool__(self):
        return bool(self._by_source)

    def joined(self, *handlers):
        return SourceHandlers((*self._by_source.values(), *handlers))


@dataclass(frozen=True)
class CalendarProvider:
    """`adapter(connection_id, config, transport=None)`; sends_invitations None: cannot say."""

    name: str
    adapter: Callable
    connections: Callable | None = None
    sends_invitations: bool | None = None

    def __post_init__(self):
        _require(_key(self.name), "A calendar provider is a lowercase connection type")
        _require(callable(self.adapter), "A calendar provider adapter is a class")
        _require(self.connections is None or callable(self.connections),
                 "A calendar provider's connections are a function")


class NativeOrientation(Protocol):
    def __call__(self, prepared: bool, ordubashy: bool, *, agentic_view) -> str: ...


class NativeGuidance(Protocol):
    def __call__(self, *, agentic_view) -> str: ...


@dataclass(frozen=True)
class NativeConnection:
    """status(paths, agent_id); entry and files(paths, workspace, agent_id); `retires` are old server names."""

    name: str
    server: str
    status: Callable
    entry: Callable
    files: Callable
    orientation: NativeOrientation
    guidance: NativeGuidance
    retires: tuple = ()
    roles: tuple = ()
    tools: tuple = ()
    require_new_binding: bool = False

    def __post_init__(self):
        for name in ("name", "server"):
            _require(_dashed_key(getattr(self, name)), f"A native connection {name} is a bounded lowercase name")
        _require(all(map(_dashed_key, self.roles)),
                 "A native connection's default roles are bounded lowercase role ids")
        _require(type(self.require_new_binding) is bool and all(map(_key, self.tools)),
                 "Invalid native connection tools or ownership contract")
        for name in ("status", "entry", "files", "orientation", "guidance"):
            _require(callable(getattr(self, name)), f"Native connection {name} must be callable")


@dataclass(frozen=True)
class ServiceDeclaration:
    """stop(name, service, timeout) returns a QuiescenceProof."""

    name: str
    service: object
    start_before: str
    stop_before: str
    start: Callable | None = None
    stop: Callable | None = None
    running: Callable | None = None
    timeout: float = 5

    def __post_init__(self):
        _require(_key(self.name) and self.service is not None,
                 "A service declaration needs a lowercase name and a service")
        _require(all(isinstance(value, str) and value for value in (self.start_before, self.stop_before)),
                 f"Service {self.name} must name its start-before and stop-before anchors")


@dataclass(frozen=True)
class OwnerRoute:
    """`path` follows /api/; handler is async (api, request, actor, request_id), run after the owner checks."""

    method: str
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class IntegrationRoute:
    """/api/integrations/<slug>/<path>; handler is async (api, request, actor, request_id)."""

    slug: str
    method: str
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class AgentRoute:
    """`path` includes "agent" and the extension id; handler is async (api, request) and authenticates the agent."""

    method: str | None
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class OperationGuard:
    """check(request, name, args, options) returns invocation options or raises; `names` is a predicate."""

    names: Callable
    check: Callable


@dataclass(frozen=True)
class FrameRule:
    path: str
    origin: str
    prefix: bool = False

    def __post_init__(self):
        _require(self.path.startswith("/") and ".." not in self.path.split("/") and self.origin,
                 "A frame rule needs an absolute path and an origin")


@dataclass(frozen=True)
class Assets:

    directory: Path
    scripts: tuple = ()
    styles: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "directory", Path(self.directory))
        for kind in ("scripts", "styles"):
            names = tuple(getattr(self, kind))
            _require(all(isinstance(name, str) and ASSET_NAME.fullmatch(name) for name in names),
                     f"Extension {kind} are plain file names")
            object.__setattr__(self, kind, names)

    def names(self):
        return (*self.scripts, *self.styles)


@dataclass(frozen=True)
class WebContribution:
    routes: tuple = ()
    framing: tuple = ()


@dataclass(frozen=True)
class SetupStatus:
    """`link` is for the owner's card only; `open_url` is a sign-in's."""

    state: str
    note: str = ""
    image: bool = False
    open_url: str | None = None
    link: str | None = None

    def __post_init__(self):
        _require(self.state in SETUP_STATES, "A set-up status is not_set_up, setting_up, ready or needs_attention")
        _require(isinstance(self.note, str) and isinstance(self.image, bool),
                 "A set-up status note is text and its image flag is true or false")
        _require(self.open_url is None or isinstance(self.open_url, str), "A set-up status open_url is text")
        _require(self.link is None or (isinstance(self.link, str) and self.link),
                 "A set-up status link is text, or left out")


@dataclass(frozen=True)
class SetupStart:
    by: str
    agent_id: str | None = None
    return_url: str | None = None

    def __post_init__(self):
        _require(self.by in SETUP_STARTERS, "Set-up is started by the owner or by Ordubashy")
        _require(self.by != "ordubashy" or (isinstance(self.agent_id, str) and self.agent_id),
                 "A set-up Ordubashy starts names his agent id")
        _require(self.return_url is None or (self.by == "owner" and isinstance(self.return_url, str)),
                 "Only the owner's start carries a return address")


class SetupHandler(Protocol):
    """Notes and errors never contain any part of a value."""

    def status(self) -> SetupStatus: ...
    def start(self, request: SetupStart) -> SetupStatus: ...
    def accept(self, values: Mapping[str, str]) -> SetupStatus: ...
    def image(self) -> bytes | None: ...
    def cancel(self) -> SetupStatus: ...
    def disconnect(self) -> SetupStatus: ...


def _none(self):
    return None


def _empty(self):
    return ()


def _no_map(self):
    return {}


class Extension:

    id = ""
    # tables(): StorageContribution values of a contract extension's own tables, every object named <id>_...
    storage = tables = catalog = history = workspace_types = item_kinds = sources = calendar_providers = _empty
    # mail_accounts(): dicts {"kind": "gmail", "address", "client_id", "client_secret", "refresh_token", "account_id"?}
    # mail_arrival_sources(): objects with `name` and arrivals(after, limit) -> {"items": [{"seq", "account_id",
    # "address", "sender", "subject"}] oldest first, "latest": int | None (keep the cursor)}
    mail_accounts = mail_arrival_sources = native_connections = global_capabilities = _empty
    global_discovery_operations = note_derivations = operation_guards = _empty
    services = owner_routes = integration_routes = agent_routes = _empty
    # exact operation -> before-override rule
    policy_rules = _no_map
    operation_guidance = _no_map  # operation -> callable(agentic_view)
    signoff_outcomes = _no_map  # operation -> callable(row, uow, detail)
    private_signoffs = _no_map  # operation -> predicate(ctx, uow)
    owner_input_sources = _no_map  # input type -> source adapter
    package_validators = _no_map  # plugin id -> validator(package)
    error_statuses = _no_map  # error code -> HTTP status
    # Tables private_signoffs reads; None: not said, so no count of the Todo board is reused.
    private_signoff_tables = None
    # Tables signoff_outcomes reads; None: not said, so the tag follows every write. Likewise reply_notification_tables.
    signoff_outcome_tables = reply_notification_tables = None
    owner_notifications = assets = _none
    integration_adapter = _none  # else adapter(uow, credential_row) -> identity | None
    setup_handler = _none  # SetupHandler of a contract extension, asked only after install

    def reply_notifications(self, uow):
        return ()

    def install(self, runtime):
        """No worker starts here."""

    def web(self, api, *, agent_only):
        return WebContribution()


class _Counting(Mapping):
    """{name: (extension id, value)}, counted only while ready(id)."""

    def __init__(self, entries, ready):
        self._entries, self._ready = dict(entries), ready

    def _counted(self):
        asked = {}
        for name, (ext_id, value) in self._entries.items():
            if ext_id not in asked:
                asked[ext_id] = bool(self._ready(ext_id))
            if asked[ext_id]:
                yield name, value

    def __getitem__(self, name):
        entry = self._entries.get(name)
        if entry is None or not self._ready(entry[0]):
            raise KeyError(name)
        return entry[1]

    def __iter__(self):
        return iter(dict(self._counted()))

    def __len__(self):
        return len(dict(self._counted()))

    def __repr__(self):
        return f"{type(self).__name__}({dict(self._counted())!r})"


def _operations(extension):
    return {entry.name for contribution in extension.catalog() for entry in contribution.entries}


def _chain(hook):
    def collect(self):
        return tuple(value for extension in self.extensions for value in getattr(extension, hook)())
    return collect


@dataclass(frozen=True)
class ExtensionSet:

    extensions: tuple = ()

    def __post_init__(self):
        ordered = tuple(self.extensions)
        for extension in ordered:
            _require(isinstance(extension, Extension) and EXTENSION_ID.fullmatch(extension.id or ""),
                     "A selected extension must be an Extension with a lowercase id")
        counts = Counter(extension.id for extension in ordered)
        if len(counts) != len(ordered):
            raise _invalid("Duplicate extension id: " + ", ".join(sorted(k for k, n in counts.items() if n > 1)))
        selected = tuple(sorted(ordered, key=lambda extension: extension.id))

        def keep(name, value):
            object.__setattr__(self, name, value)

        keep("extensions", selected)
        capabilities = set()
        for extension in selected:
            for name in extension.global_capabilities():
                _require(_key(name) and name not in capabilities, "Duplicate or invalid extension global capability")
                capabilities.add(name)
        keep("global_capabilities", frozenset(capabilities))
        discovery = set()
        for extension in selected:
            names = set(extension.global_discovery_operations())
            _require(names <= _operations(extension),
                     "Global discovery requires the extension's own operation declarations")
            discovery |= names
        keep("global_discovery_operations", frozenset(discovery))
        keep("_readiness", None)
        keep("sources", SourceHandlers(self._counted_source(extension.id, handler)
                                       for extension in selected for handler in extension.sources()))
        validators, calendars, connections, statuses = {}, {}, {}, {}
        for extension in selected:
            for plugin, validator in dict(extension.package_validators()).items():
                if plugin in validators or not callable(validator):
                    raise _invalid(f"Duplicate or invalid package validator: {plugin}")
                validators[plugin] = validator
            for provider in extension.calendar_providers():
                _require(isinstance(provider, CalendarProvider) and provider.name not in calendars,
                         "Duplicate or invalid calendar provider")
                calendars[provider.name] = (extension.id, provider)
            for connection in extension.native_connections():
                _require(isinstance(connection, NativeConnection) and connection.name not in connections,
                         "Duplicate or invalid native connection")
                connections[connection.name] = (extension.id, connection)
            for code, status in dict(extension.error_statuses()).items():
                if code in statuses or type(status) is not int or not 400 <= status <= 599:
                    raise _invalid(f"Duplicate or invalid error mapping: {code}")
                statuses[code] = status
        adapters = [adapter for extension in selected if (adapter := extension.integration_adapter())]
        _require(len(adapters) <= 1, "Only one integration credential adapter can be selected")
        arrivals, names = [], {BUILT_IN_MAIL_SOURCE}
        for extension in selected:
            for source in extension.mail_arrival_sources():
                name = getattr(source, "name", None)
                _require(_key(name) and name not in names and callable(getattr(source, "arrivals", None)),
                         f"Duplicate or invalid mail arrival source from extension {extension.id}")
                names.add(name)
                arrivals.append(source)
        keep("mail_arrival_sources", tuple(arrivals))
        keep("package_validators", MappingProxyType(validators))

        def counting(field, optional=False):
            return _Counting({name: (owner, getattr(item, field)) for name, (owner, item) in calendars.items()
                              if not optional or getattr(item, field) is not None}, self.ready)

        keep("calendar_providers", counting("adapter"))
        keep("calendar_sends_invitations", counting("sends_invitations"))
        keep("calendar_connections", counting("connections", optional=True))
        keep("native_connections", _Counting(connections, self.ready))
        keep("error_statuses", MappingProxyType(statuses))
        keep("integration_adapter", adapters[0] if adapters else None)
        for hook in ("policy_rules", "private_signoffs", "signoff_outcomes", "operation_guidance",
                     "owner_input_sources"):
            values = {}
            for extension in selected:
                declared = _operations(extension)
                for key, value in getattr(extension, hook)().items():
                    if key in values or not _key(key):
                        raise _invalid(f"Duplicate or invalid {hook} key: {key}")
                    if hook == "owner_input_sources":
                        _require(all(callable(getattr(value, method, None)) for method in OWNER_INPUT_SOURCE_METHODS),
                                 f"Incomplete owner input source: {key}")
                    else:
                        _require(key in declared and callable(value),
                                 f"{hook} must name this extension's own operation: {key}")
                    values[key] = value
            keep(hook, MappingProxyType(values))
        _require(sum(extension.owner_notifications() is not None for extension in selected) <= 1,
                 "Select at most one owner reminder delivery transport")
        assets = {}
        for extension in selected:
            declared = extension.assets()
            if declared is not None:
                _require(isinstance(declared, Assets), f"Extension {extension.id} assets must be an Assets value")
                assets[extension.id] = declared
        keep("assets", MappingProxyType(assets))
        self.routes()  # refuse namespace faults and collisions at selection

    def __bool__(self):
        return bool(self.extensions)

    def bind_readiness(self, ready):
        object.__setattr__(self, "_readiness", ready)

    def ready(self, ext_id):
        return self._readiness is None or bool(self._readiness(ext_id))

    def owner_transport(self):
        for extension in self.extensions:
            transport = extension.owner_notifications()
            if transport is not None and self.ready(extension.id):
                return extension, transport
        return None

    def _counted_source(self, ext_id, handler):
        """Stops new events only; stored ones stay visible."""
        if not isinstance(handler, SourceHandler) or handler.targets is None:
            return handler
        targets = handler.targets

        def counted(*arguments, **options):
            return targets(*arguments, **options) if self.ready(ext_id) else []
        return replace(handler, targets=counted)

    @property
    def ids(self):
        return tuple(extension.id for extension in self.extensions)

    storage = _chain("storage")
    catalog = _chain("catalog")
    history = _chain("history")
    workspace_types = _chain("workspace_types")
    item_kinds = _chain("item_kinds")
    operation_guards = _chain("operation_guards")
    note_derivations = _chain("note_derivations")

    def instances(self):
        return MappingProxyType({extension.id: extension for extension in self.extensions})

    def mail_accounts(self):
        accounts = []
        for extension in self.extensions:
            if not self.ready(extension.id):
                continue
            try:
                found = tuple(extension.mail_accounts())
            except Exception:
                LOGGER.warning("Extension %s could not list its mail accounts", extension.id)
                continue
            accounts.extend(dict(account) for account in found if isinstance(account, Mapping))
        return tuple(accounts)

    def routes(self):
        """(owner, integration, agent) maps."""
        owner, integration, agent = {}, {}, {}
        for extension in self.extensions:
            for route in extension.owner_routes():
                path = tuple(route.path)
                reserved = path[:2] == ("root", "integrations") or path[:3] == ("root", "extensions", extension.id)
                if not reserved or len(path) < 3:
                    raise _invalid(f"Extension {extension.id} owner route {'/'.join(path)} is not in its reserved "
                                   "namespace")
                if (route.method, path) in owner:
                    raise _invalid(f"Duplicate owner route: {route.method} {'/'.join(path)}")
                owner[route.method, path] = route.handler
            for route in extension.integration_routes():
                key = (route.slug, route.method, tuple(route.path))
                if key in integration or not SOURCE_KEY.fullmatch(route.slug):
                    raise _invalid(f"Duplicate or invalid integration route: {route.slug}/{'/'.join(route.path)}")
                integration[key] = route.handler
            for route in extension.agent_routes():
                path = tuple(route.path)
                if path[:2] != ("agent", extension.id) or len(path) < 3:
                    raise _invalid(f"Extension {extension.id} agent route {'/'.join(path)} is not in its reserved "
                                   "namespace")
                if (route.method, path) in agent:
                    raise _invalid(f"Duplicate agent route: {'/'.join(path)}")
                agent[route.method, path] = route.handler
        return MappingProxyType(owner), MappingProxyType(integration), MappingProxyType(agent)

    def shell_assets(self):
        return {"extensions": [{"id": ext_id, "assets": {
            kind: [f"/extensions/{ext_id}/assets/{name}" for name in getattr(assets, kind)]
            for kind in ("scripts", "styles")}} for ext_id, assets in self.assets.items()]}

    def asset_file(self, extension_id, name):
        assets = self.assets.get(extension_id)
        if assets is None or name not in assets.names():
            return None
        root = assets.directory.resolve()
        path = (root / name).resolve()
        return path if path.parent == root and path.is_file() else None

    def install(self, runtime):
        for extension in self.extensions:
            extension.install(runtime)
        return self.ids


NO_EXTENSIONS = ExtensionSet(())
NO_SOURCES = NO_EXTENSIONS.sources

# Factories folded into another extension; an old entry is read as its replacement.
RETIRED_FACTORIES = {("qorqut_google_calendar.extension", "create"): ("qorqut_google.extension", "create")}


def validate_entries(entries):
    """((module, attribute, config), ...), without importing."""
    if entries is None:
        return ()
    _require(isinstance(entries, (list, tuple)), "The extensions setting must be a list")
    listed = []
    for position, entry in enumerate(entries):
        _require(isinstance(entry, Mapping) and not set(entry) - {"factory", "config"} and "factory" in entry,
                 f"Extension entry {position} must be an object with a factory and an optional config")
        match = FACTORY.fullmatch(entry["factory"]) if isinstance(entry["factory"], str) else None
        config = entry.get("config", {})
        _require(match is not None and isinstance(config, Mapping),
                 f"Extension entry {position} names an invalid factory or configuration")
        listed.append((match.groups(), dict(config)))
    named = {factory for factory, _ in listed}
    parsed = {}
    for factory, config in listed:
        renamed = RETIRED_FACTORIES.get(factory)
        if renamed is not None:
            if renamed in named or renamed in parsed:
                continue
            factory = renamed
        _require(factory not in parsed, f"Extension factory selected twice: {':'.join(factory)}")
        parsed[factory] = config
    return tuple((*factory, config) for factory, config in parsed.items())


def select(entries=None, *, instances=None):
    chosen = list(instances or ())
    for module_name, attribute, config in validate_entries(entries):
        label = f"Selected extension {module_name}:{attribute}"
        try:
            factory = getattr(importlib.import_module(module_name), attribute)
        except (ImportError, AttributeError) as exc:
            raise _invalid(f"{label} is not installed or has no such factory") from exc
        _require(callable(factory), f"{label} is not callable")
        chosen.append(factory(config))
    return ExtensionSet(tuple(chosen)) if chosen else NO_EXTENSIONS


def installed_selection(configuration=None, *, instances=None):
    if configuration is None:
        from qorqut.installation import installation_config
        configuration = installation_config() or {}
    return select(configuration.get("extensions"), instances=instances)


def arrange(steps, stop_order, declarations, make_step):
    steps, stop_order, declarations = list(steps), list(stop_order), tuple(declarations)
    names = {step.name for step in steps} | set(stop_order)
    for declaration in declarations:
        _require(declaration.name not in names, f"Duplicate lifecycle step: {declaration.name}")
        names.add(declaration.name)

    def ordered(initial, attribute):
        result, pending = list(initial), list(declarations)
        available = set(initial) | {item.name for item in declarations}
        for item in pending:
            anchor = getattr(item, attribute)
            _require(anchor in available, f"Service {item.name} names an unknown anchor: {anchor}")
        while pending:
            remaining = []
            for item in pending:
                anchor = getattr(item, attribute)
                if anchor in result:
                    result.insert(result.index(anchor), item.name)
                else:
                    remaining.append(item)
            _require(len(remaining) < len(pending), f"Cyclic lifecycle anchors for {attribute}")
            pending = remaining
        return result

    start_names = ordered([step.name for step in steps], "start_before")
    stop_names = ordered(stop_order, "stop_before")
    by_name = {step.name: step for step in steps}
    by_name.update((item.name, make_step(item)) for item in declarations)
    return tuple(by_name[name] for name in start_names), tuple(stop_names)
