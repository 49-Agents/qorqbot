"""Trusted startup selection and the small composition of installed extensions.

An extension is an installed Python package that the owner names in the private installation configuration:

    "extensions": [{"factory": "qorqut_paper.extension:create", "config": {...}}]

Only that list (or an explicit Python injection in tests) can name a factory. Selection is fixed for the process: nothing
here reads a factory from a request, an API, an agent profile, a Project document or a directory scan, and nothing loads,
unloads or replaces an extension afterwards. ``select`` imports only the selected factory modules, validates the
declarations they return and refuses duplicates and unknown anchors; a selected package or configuration that is
unavailable is an error, never a fallback to a host implementation.

An ``Extension`` object is the immutable declaration made by its factory (no network, worker, credential or database
access) and, after ``install(runtime)``, the one instance that ``runtime.extensions[id]`` holds. Core consumes the
declarations through a few explicit lists and maps at the call sites that used to name Paper or content directly:

* storage contributions join the host ``HostComposition`` (and so its fingerprint) before it is frozen;
* catalog metadata, plugin package validators, workspace types and typed item kinds join the registries before any
  resolver uses them; operation handlers are registered by ``install`` on the still-open registry;
* lifecycle steps name an existing start-before and stop-before anchor, and recovery drains them as named writers;
* source handlers are looked up by exact source key by the one inbox finalizer and the inbox, Focus and Task readers;
* mail accounts (``mail_accounts``, asked at every start of the built-in email engine) and mail arrival sources
  (``mail_arrival_sources``, asked by the new-mail note writer) are plain data and plain objects: no worker starts there;
* native preparation contributions and calendar-provider adapters are ordinary objects with ordinary methods (the
  integrated Project-creation and agent-preparation code makes no extension call: an extension's workers read current
  database state, so those sites have nothing to call);
* routes, assets, framing rules and error mappings are consumed by the HTTP and web composition, which keeps its own
  authentication, origin, CSRF and bearer-scope checks: a route contribution grants no authority.

There is no marketplace, no event bus and no second policy engine here; a hook an extension does not use costs nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol

from dataclasses import dataclass, replace
import importlib
import logging
from pathlib import Path
import re
from types import MappingProxyType

from qorqut_operations.contracts import DomainError, PolicyDecision

LOGGER = logging.getLogger(__name__)

# What reaches other people in the owner's name (an email, a message, a calendar invitation) is proposed by the coordinator
# alone: a worker sends him the request and he prepares the whole Signoff. The refusal says so.
OWNER_SENDS_REFUSAL = ("Only Ordubashy proposes an email, a message or a calendar invitation to other people. Send him one "
                       "message (agents_message_send) with the Task, who it goes to, what it answers and the text you "
                       "suggest; he prepares the Signoff.")


def owner_sends_decision(role_id):
    """For the policy rule of a tool that sends in the owner's name: the refusal for every role but the coordinator, and
    None for him, so that the tool's own rule goes on to decide. The text reaches the refused caller as the error message."""
    if role_id != "ordubashy":
        return PolicyDecision("deny", "owner_sends_ordubashy_only", {"refusal": OWNER_SENDS_REFUSAL})

EXTENSION_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FACTORY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*):([A-Za-z_][A-Za-z0-9_]*)$")
SOURCE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# The name of the arrival source the host's own email engine is; no extension's source may take it.
BUILT_IN_MAIL_SOURCE = "mail_engine"
# What one source of ``owner_input_sources()`` gives: the methods the host asks of it (receipts, evidence, wake
# reconciliation).
OWNER_INPUT_SOURCE_METHODS = ("association", "references", "authorize", "reconcile", "record", "evidence",
                              "owner_predicate")
ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _invalid(message, **details):
    return DomainError("invalid_installation", message, details=details or None)


@dataclass(frozen=True)
class SourceHandler:
    """The handlers of one exact inbox source / resource key (a table such as ``outreach_events``).

    Every callable is optional; a source without a handler stays unavailable and is never visible by default.
    ``row(uow, project, identity)`` returns the canonical record (events, Focus). ``targets(uow, data, project, actor)``
    turns one trigger capture of the source into ``(table, record, actor, event_type, recipients)`` tuples for the one
    inbox finalizer. ``subscription_visible(service, ctx, identity, project, uow)`` and
    ``event_visible(service, ctx, row, uow)`` are the current-authorization checks of a subscription and of a delivered
    event. ``pointer`` is ``(item field, callable(ctx, row, uow))`` and decorates a delivered event. ``reference(inbox,
    ctx, item, project, uow)`` resolves a typed Focus reference of ``item_type`` to its card fields."""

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
        if not isinstance(self.source, str) or not SOURCE_KEY.fullmatch(self.source):
            raise _invalid("A source handler needs an exact lowercase source key")
        if self.item_type is not None and (not isinstance(self.item_type, str) or not SOURCE_KEY.fullmatch(self.item_type)):
            raise _invalid("A source handler item type is a lowercase name")
        for name in ("row", "targets", "subscription_visible", "event_visible", "reference"):
            if getattr(self, name) is not None and not callable(getattr(self, name)):
                raise _invalid(f"Source handler {name} must be callable")
        if self.pointer is not None and (not isinstance(self.pointer, tuple) or len(self.pointer) != 2
                                         or not isinstance(self.pointer[0], str) or not callable(self.pointer[1])):
            raise _invalid("A source handler pointer is (field name, callable)")


class SourceHandlers:
    """Frozen exact-key lookup of the selected extensions' source handlers (empty for a core-only host)."""

    def __init__(self, handlers=()):
        by_source, by_type = {}, {}
        for handler in handlers:
            if not isinstance(handler, SourceHandler):
                raise _invalid("Only SourceHandler values can be registered")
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
        """``{source key: typed reference name}`` of the handlers that declare a reference type."""
        return {key: handler.item_type for key, handler in self._by_source.items() if handler.item_type}

    def __bool__(self):
        return bool(self._by_source)

    def joined(self, *handlers):
        """These handlers and ``handlers`` of the host itself, as one lookup. Used once, where the host builds its inbox:
        a source the host owns (new-mail notes) is not an extension's and so is not part of any selection."""
        return SourceHandlers((*self._by_source.values(), *handlers))


@dataclass(frozen=True)
class CalendarProvider:
    """One calendar connection type an extension supplies to the host's ``calendar_*`` operations (``google``, ``fastmail``).
    Core ships no adapter: a connection type no selected extension supplies is ``provider_unavailable``.

    ``name`` is the ``provider`` value of a connection in the private calendar configuration; ``adapter`` is a class built
    as ``adapter(connection_id, config, transport=None)`` that is a context manager with the host's calendar provider
    methods (``qorqut.calendar.providers.Provider`` is its base). It grants nothing: access still requires the Global
    calendar capability and the host's calendar authority. ``sends_invitations`` says whether the provider itself tells
    an event's guests about a new, changed or cancelled event: True when it does, False when it certainly tells nobody,
    None when it cannot say. A provider that says nothing must never be reported as having sent nothing."""

    name: str
    adapter: Callable
    connections: Callable | None = None
    sends_invitations: bool | None = None

    def __post_init__(self):
        if not isinstance(self.name, str) or not SOURCE_KEY.fullmatch(self.name):
            raise _invalid("A calendar provider is a lowercase connection type")
        if not callable(self.adapter):
            raise _invalid("A calendar provider adapter is a class")
        if self.connections is not None and not callable(self.connections):
            raise _invalid("A calendar provider's connections are a function")


class NativeOrientation(Protocol):
    def __call__(self, prepared: bool, ordubashy: bool, *, agentic_view) -> str: ...


class NativeGuidance(Protocol):
    def __call__(self, *, agentic_view) -> str: ...


@dataclass(frozen=True)
class NativeConnection:
    """One managed MCP server an installed extension can prepare for an agent whose role declares ``name`` among its
    ``external_connections`` (``name`` is that role-declared name, ``server`` the managed MCP server it becomes) or whose
    role id is one of ``roles`` (the general roles the selected extension serves without the role package naming it). Core
    merges it with its ordinary projection and keeps unrelated servers. ``paths`` is the instance's ``InstancePaths``.

    ``status(paths, agent_id)`` says ``{"prepared": bool, "reason": ...}`` without reading a secret;
    ``entry(paths, workspace, agent_id)`` returns the Claude/Codex server entry; ``files(paths, workspace, agent_id)`` the
    generated helper files, each under the managed integration directory; ``orientation(prepared, ordubashy, *, agentic_view)`` and
    ``guidance(*, agentic_view)`` the readiness and instruction fragments. ``retires`` names older managed server names removed on
    refresh. The injected view supplies current authored prose. Callbacks must not fall back to pinned text
    when a managed resource is absent; native readiness, helpers and credentials remain native authority."""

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
            if not isinstance(getattr(self, name), str) or not SOURCE_KEY.fullmatch(getattr(self, name).replace("-", "_")):
                raise _invalid(f"A native connection {name} is a bounded lowercase name")
        if not all(isinstance(role, str) and SOURCE_KEY.fullmatch(role.replace("-", "_")) for role in self.roles):
            raise _invalid("A native connection's default roles are bounded lowercase role ids")
        if type(self.require_new_binding) is not bool or any(not isinstance(tool, str) or not SOURCE_KEY.fullmatch(tool) for tool in self.tools):
            raise _invalid("Invalid native connection tools or ownership contract")
        for name in ("status", "entry", "files", "orientation", "guidance"):
            if not callable(getattr(self, name)):
                raise _invalid(f"Native connection {name} must be callable")


@dataclass(frozen=True)
class ServiceDeclaration:
    """One lifecycle step of an extension service (a worker with start/stop).

    ``start_before`` and ``stop_before`` name existing core steps; the step starts ahead of the first and stops ahead of
    the second, so the retained orderings hold. ``stop`` is the explicit stop adapter ``(name, service, timeout)`` that
    returns a ``QuiescenceProof`` only on positive evidence (``service.stopping``). Every declared service is a
    required recovery writer of the barrier while its extension is selected."""

    name: str
    service: object
    start_before: str
    stop_before: str
    start: Callable | None = None
    stop: Callable | None = None
    running: Callable | None = None
    timeout: float = 5

    def __post_init__(self):
        if not isinstance(self.name, str) or not SOURCE_KEY.fullmatch(self.name) or self.service is None:
            raise _invalid("A service declaration needs a lowercase name and a service")
        if not all(isinstance(value, str) and value for value in (self.start_before, self.stop_before)):
            raise _invalid(f"Service {self.name} must name its start-before and stop-before anchors")


@dataclass(frozen=True)
class OwnerRoute:
    """An owner-dashboard API route, run after the owner cookie, Origin/Host/CSRF and authority checks.

    ``path`` is the exact API path after ``/api/``. ``handler`` is ``async handler(api, request, actor, request_id)`` with
    the established ``HTTPAPI`` helpers; it returns a Starlette response."""

    method: str
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class IntegrationRoute:
    """A route under ``/api/integrations/<slug>/...`` served after the generic integration bearer dispatch.

    ``path`` is the tuple after the slug; ``handler`` is ``async handler(api, request, actor, request_id)`` where
    ``actor`` is the authenticated integration identity. Its slug must own the route (checked by core)."""

    slug: str
    method: str
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class AgentRoute:
    """An agent-credential route under ``/api/agent/...`` (``path`` is the exact tuple including ``agent`` and the
    extension id). ``handler`` is ``async handler(api, request)`` and authenticates the agent itself."""

    method: str | None
    path: tuple
    handler: Callable


@dataclass(frozen=True)
class OperationGuard:
    """Owner-boundary guard for dashboard operation names: ``check(request, name, args, options)`` returns the (possibly
    adjusted) invocation options or raises. ``names`` is a predicate over the operation name."""

    names: Callable
    check: Callable


@dataclass(frozen=True)
class FrameRule:
    """An exact path or prefix whose responses may be framed by ``origin`` (everything else stays unframeable)."""

    path: str
    origin: str
    prefix: bool = False

    def __post_init__(self):
        if not self.path.startswith("/") or ".." in self.path.split("/") or not self.origin:
            raise _invalid("A frame rule needs an absolute path and an origin")


@dataclass(frozen=True)
class Assets:
    """Package-owned UI assets: a directory and the file names it serves, only beneath /extensions/<id>/assets/."""

    directory: Path
    scripts: tuple = ()
    styles: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "directory", Path(self.directory))
        for kind in ("scripts", "styles"):
            names = tuple(getattr(self, kind))
            if any(not isinstance(name, str) or not ASSET_NAME.fullmatch(name) for name in names):
                raise _invalid(f"Extension {kind} are plain file names")
            object.__setattr__(self, kind, names)

    def names(self):
        return (*self.scripts, *self.styles)


@dataclass(frozen=True)
class WebContribution:
    """ASGI routes inserted before the wildcard API route and the framing rules that belong to them."""

    routes: tuple = ()
    framing: tuple = ()


# -- set-up of a contract extension (EXTENSION-CONTRACT.md sections 3 and 10) ---------------------------------------
SETUP_STATES = frozenset({"not_set_up", "setting_up", "ready", "needs_attention"})
SETUP_STARTERS = frozenset({"owner", "ordubashy"})


@dataclass(frozen=True)
class SetupStatus:
    """What a set-up handler knows of its extension. ``not_installed`` and ``unsupported`` are the registry's, never a
    handler's. ``note`` is the owner's plain sentence and never holds a key, a code, a path or an image; ``image`` says a
    pairing code image can be fetched now; ``link`` is the address the owner opens on the device that has the outside
    service (a pairing whose code is in the link), served to the owner's card and stored nowhere; ``open_url`` is where the
    owner's browser goes next for a sign-in."""

    state: str
    note: str = ""
    image: bool = False
    open_url: str | None = None
    link: str | None = None

    def __post_init__(self):
        if self.state not in SETUP_STATES:
            raise _invalid("A set-up status is not_set_up, setting_up, ready or needs_attention")
        if not isinstance(self.note, str) or not isinstance(self.image, bool):
            raise _invalid("A set-up status note is text and its image flag is true or false")
        if self.open_url is not None and not isinstance(self.open_url, str):
            raise _invalid("A set-up status open_url is text")
        if self.link is not None and (not isinstance(self.link, str) or not self.link):
            raise _invalid("A set-up status link is text, or left out")


@dataclass(frozen=True)
class SetupStart:
    """Who asked for set-up to start. ``agent_id`` is the configured Ordubashy when he asked; ``return_url`` is the
    dashboard address a sign-in sends the owner back to, given on the owner's own starts only."""

    by: str
    agent_id: str | None = None
    return_url: str | None = None

    def __post_init__(self):
        if self.by not in SETUP_STARTERS:
            raise _invalid("Set-up is started by the owner or by Ordubashy")
        if self.by == "ordubashy" and not (isinstance(self.agent_id, str) and self.agent_id):
            raise _invalid("A set-up Ordubashy starts names his agent id")
        if self.return_url is not None and (self.by != "owner" or not isinstance(self.return_url, str)):
            raise _invalid("Only the owner's start carries a return address")


class SetupHandler(Protocol):
    """The one set-up interface of a contract extension (rule 6). Every method returns what the handler now knows; the
    status itself is stored by the registry. ``status`` reads the extension's own private files only and contacts
    nothing; while nothing is saved it reads nothing. ``accept`` takes the values (the fields of a key, typed by the
    owner or handed in by Ordubashy, or the returned parameters of a sign-in) and never returns or raises them. Every
    ``note`` and every error message is shown to the owner and to Ordubashy, so it never contains any part of a value.
    ``image`` is the PNG code image of a pairing, for the owner's route only."""

    def status(self) -> SetupStatus: ...
    def start(self, request: SetupStart) -> SetupStatus: ...
    def accept(self, values: Mapping[str, str]) -> SetupStatus: ...
    def image(self) -> bytes | None: ...
    def cancel(self) -> SetupStatus: ...
    def disconnect(self) -> SetupStatus: ...


class Extension:
    """Base class: every hook is empty. An extension overrides only what it contributes."""

    id = ""

    # -- declarations, made before the Assembly, registry and resolvers exist --------------------------------------
    def storage(self):
        """Typed engine storage/transaction contributions (their DDL and table specs)."""
        return ()

    def tables(self):
        """The tables of a contract extension's own: ``StorageContribution`` values with only statements, table
        specifications and immutable columns, every object named ``<id>_...``. Qorqbot makes them in the store at start
        and keeps them in the store's record (``qorqut.composition.extension_tables``). ``ExtensionSet`` never calls it, so
        the composition of today's extensions cannot see it."""
        return ()

    def catalog(self):
        """``CatalogContribution`` values with the operation metadata (and history classifications)."""
        return ()

    def history(self):
        """``HistoryContribution`` values: the extension's exported tables and explicit exclusions (no secrets). Only
        today's extensions declare it: a contract extension's own tables are recorded tables, which the store's record
        classifies itself (``extension_registry.CONTRACT_PARTS`` does not take ``history``)."""
        return ()

    def package_validators(self):
        """``{plugin id: validator(package)}`` for installed plugin packages this extension owns."""
        return {}

    def workspace_types(self):
        return ()

    def item_kinds(self):
        """Engine ``ItemContribution`` values for typed references (Focus, Task notes, relationships)."""
        return ()

    def sources(self):
        return ()

    def calendar_providers(self):
        """``CalendarProvider`` values: connection types the host's calendar operations can use."""
        return ()

    def mail_accounts(self):
        """Mail accounts the built-in email engine should hold now, as plain dicts ``{"kind": "gmail", "address",
        "client_id", "client_secret", "refresh_token"}`` (``"account_id"`` is optional; the host derives it from the
        address). Asked after every engine start, so it reads the current connection and keeps nothing; the engine holds
        the credentials in memory only. An extension with no connected mailbox returns ``()``."""
        return ()

    def mail_arrival_sources(self):
        """Objects with a lowercase ``name`` and ``arrivals(after, limit) -> {"items": [...], "latest": int | None}``: where
        the new-mail note writer asks for mail that arrived after its own cursor (``items`` oldest first, each with an
        integer ``seq``, ``account_id``, ``address``, ``sender``, ``subject``; ``latest`` None means "nothing to report,
        keep the cursor"). The built-in engine is always one source; this adds others (an engine the extension is
        configured for). Declared without a connection: nothing is contacted until ``arrivals`` is called."""
        return ()

    def native_connections(self):
        return ()

    def global_capabilities(self):
        """Additional profile grants available only while this extension is selected."""
        return ()

    def global_discovery_operations(self):
        """Owned operations whose effective configuration evaluates the global scope independently."""
        return ()

    def note_derivations(self):
        """Callables ``(ctx, uow, message) -> reference | None`` resolved on read for Task discussion messages."""
        return ()

    def error_statuses(self):
        """``{error code: HTTP status}`` for the extension's own domain errors."""
        return {}

    def operation_guards(self):
        return ()

    def policy_rules(self):
        """Exact operation -> before-override rule; only operations declared by this extension may be named."""
        return {}

    def operation_guidance(self):
        """Exact operation -> managed-text callback (agentic_view); composed only when that tool is available."""
        return {}

    # The tables the ``signoff_outcomes`` callbacks read, as a collection of table names, so the Signoff detail's tag can follow
    # those tables alone. ``None`` (the default) says nothing: while an extension with that hook has not said, the tag follows
    # every write.
    signoff_outcome_tables = None

    def signoff_outcomes(self):
        """Exact operation -> local read model callback (row, uow, detail); no provider calls."""
        return {}

    def private_signoffs(self):
        """Exact operation -> additional visibility predicate (ctx, uow); never grants ordinary Signoff access."""
        return {}

    def owner_input_sources(self):
        """Input type -> trusted source adapter for native receipt reconciliation and private evidence access."""
        return {}

    def owner_notifications(self):
        """Optional durable owner reminder transport; None leaves the reminder pending and visible."""
        return None

    # The tables ``reply_notifications`` reads, as a collection of table names, so the owner's reply tags can follow those tables
    # alone. ``None`` (the default) says nothing: while an extension with that hook has not said, the tags follow every write.
    reply_notification_tables = None

    def reply_notifications(self, uow):
        """Owner-only reply cards, including their already-authorized body, from this extension's own source."""
        return ()

    def assets(self):
        return None

    def integration_adapter(self):
        """Resolve a registered integration's bearer credential: ``adapter(uow, credential_row) -> identity | None``."""
        return None

    # -- runtime wiring: install runs once, on the open registry, before freeze ------------------------------------
    def install(self, runtime):
        """Build the runtime-bound services and register the operation handlers. No worker starts here."""

    def setup_handler(self):
        """The ``SetupHandler`` of a contract extension whose set-up kind is not ``none``, asked for only after
        ``install``. None for every other extension. (Not named ``setup``: an extension may keep that attribute.)"""
        return None

    def services(self):
        return ()

    def owner_routes(self):
        return ()

    def integration_routes(self):
        return ()

    def agent_routes(self):
        return ()

    def web(self, api, *, agent_only):
        return WebContribution()


class _Counting(Mapping):
    """A name -> value map of what the selected extensions give, read through the selection at every use: an entry counts
    only while the extension that gave it counts (``ExtensionSet.bind_readiness``). ``entries`` maps each name to
    ``(extension id, value)``."""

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

    def __contains__(self, name):
        entry = self._entries.get(name)
        return entry is not None and bool(self._ready(entry[0]))

    def __iter__(self):
        return iter([name for name, _ in self._counted()])

    def __len__(self):
        return sum(1 for _ in self._counted())

    def __repr__(self):
        return f"{type(self).__name__}({dict(self._counted())!r})"


@dataclass(frozen=True)
class ExtensionSet:
    """The immutable selection: validated extensions in id order, and the lookups core consumes."""

    extensions: tuple = ()

    def __post_init__(self):
        ordered = []
        for extension in self.extensions:
            if not isinstance(extension, Extension) or not EXTENSION_ID.fullmatch(extension.id or ""):
                raise _invalid("A selected extension must be an Extension with a lowercase id")
            ordered.append(extension)
        if len({extension.id for extension in ordered}) != len(ordered):
            raise _invalid("Duplicate extension id: " + ", ".join(sorted(
                {e.id for e in ordered if sum(1 for o in ordered if o.id == e.id) > 1})))
        object.__setattr__(self, "extensions", tuple(sorted(ordered, key=lambda extension: extension.id)))
        capabilities = set()
        for extension in self.extensions:
            for name in extension.global_capabilities():
                if not isinstance(name, str) or not SOURCE_KEY.fullmatch(name) or name in capabilities:
                    raise _invalid("Duplicate or invalid extension global capability")
                capabilities.add(name)
        object.__setattr__(self, "global_capabilities", frozenset(capabilities))
        global_discovery = set()
        for extension in self.extensions:
            declared = {entry.name for contribution in extension.catalog() for entry in contribution.entries}
            names = set(extension.global_discovery_operations())
            if not names <= declared:
                raise _invalid("Global discovery requires the extension's own operation declarations")
            global_discovery.update(names)
        object.__setattr__(self, "global_discovery_operations", frozenset(global_discovery))
        object.__setattr__(self, "_readiness", None)
        object.__setattr__(self, "sources", SourceHandlers(self._counted_source(extension.id, handler)
                                                          for extension in self.extensions
                                                          for handler in extension.sources()))
        validators, calendars, connections, statuses = {}, {}, {}, {}
        for extension in self.extensions:
            for plugin, validator in dict(extension.package_validators()).items():
                if plugin in validators or not callable(validator):
                    raise _invalid(f"Duplicate or invalid package validator: {plugin}")
                validators[plugin] = validator
            for provider in extension.calendar_providers():
                if not isinstance(provider, CalendarProvider) or provider.name in calendars:
                    raise _invalid("Duplicate or invalid calendar provider")
                calendars[provider.name] = (extension.id, provider)
            for connection in extension.native_connections():
                if not isinstance(connection, NativeConnection) or connection.name in connections:
                    raise _invalid("Duplicate or invalid native connection")
                connections[connection.name] = (extension.id, connection)
            for code, status in dict(extension.error_statuses()).items():
                if code in statuses or type(status) is not int or not 400 <= status <= 599:
                    raise _invalid(f"Duplicate or invalid error mapping: {code}")
                statuses[code] = status
        adapters = [extension.integration_adapter() for extension in self.extensions if extension.integration_adapter()]
        if len(adapters) > 1:
            raise _invalid("Only one integration credential adapter can be selected")
        arrival_sources, arrival_names = [], {BUILT_IN_MAIL_SOURCE}
        for extension in self.extensions:
            for source in extension.mail_arrival_sources():
                name = getattr(source, "name", None)
                if (not isinstance(name, str) or not SOURCE_KEY.fullmatch(name) or name in arrival_names
                        or not callable(getattr(source, "arrivals", None))):
                    raise _invalid(f"Duplicate or invalid mail arrival source from extension {extension.id}")
                arrival_names.add(name)
                arrival_sources.append(source)
        object.__setattr__(self, "mail_arrival_sources", tuple(arrival_sources))
        object.__setattr__(self, "package_validators", MappingProxyType(validators))
        # What a contract extension gives to calendars and native connections is read through the selection at each use,
        # so it counts only while the extension is ready (``bind_readiness``).
        object.__setattr__(self, "calendar_providers", _Counting(
            {name: (owner, item.adapter) for name, (owner, item) in calendars.items()}, self.ready))
        object.__setattr__(self, "calendar_sends_invitations", _Counting(
            {name: (owner, item.sends_invitations) for name, (owner, item) in calendars.items()}, self.ready))
        object.__setattr__(self, "calendar_connections", _Counting(
            {name: (owner, item.connections) for name, (owner, item) in calendars.items()
             if item.connections is not None}, self.ready))
        object.__setattr__(self, "native_connections", _Counting(connections, self.ready))
        object.__setattr__(self, "error_statuses", MappingProxyType(statuses))
        object.__setattr__(self, "integration_adapter", adapters[0] if adapters else None)
        for hook in ("policy_rules", "private_signoffs", "signoff_outcomes", "operation_guidance", "owner_input_sources"):
            values = {}
            for extension in self.extensions:
                declared = {entry.name for contribution in extension.catalog() for entry in contribution.entries}
                for key, value in getattr(extension, hook)().items():
                    if key in values or not isinstance(key, str) or not SOURCE_KEY.fullmatch(key):
                        raise _invalid(f"Duplicate or invalid {hook} key: {key}")
                    if hook != "owner_input_sources" and (key not in declared or not callable(value)):
                        raise _invalid(f"{hook} must name this extension's own operation: {key}")
                    if hook == "owner_input_sources" and not all(callable(getattr(value, method, None))
                                                                for method in OWNER_INPUT_SOURCE_METHODS):
                        raise _invalid(f"Incomplete owner input source: {key}")
                    values[key] = value
            object.__setattr__(self, hook, MappingProxyType(values))
        if sum(extension.owner_notifications() is not None for extension in self.extensions) > 1:
            raise _invalid("Select at most one owner reminder delivery transport")
        assets = {}
        for extension in self.extensions:
            declared = extension.assets()
            if declared is not None:
                if not isinstance(declared, Assets):
                    raise _invalid(f"Extension {extension.id} assets must be an Assets value")
                assets[extension.id] = declared
        object.__setattr__(self, "assets", MappingProxyType(assets))
        self.routes()  # reserved namespaces and collisions are refused at selection, not at the first request

    def __bool__(self):
        return bool(self.extensions)

    def bind_readiness(self, ready):
        """Say which extensions count. ``ready(extension id)`` is asked at each use of what an extension gives only while it
        is ready: its mail accounts, calendar providers and native connections, the new events of its inbox sources, its
        owner reminder transport and its reply cards. Until this is called every extension counts."""
        object.__setattr__(self, "_readiness", ready)

    def ready(self, ext_id) -> bool:
        """Whether the extension ``ext_id`` counts now (``bind_readiness``)."""
        return self._readiness is None or bool(self._readiness(ext_id))

    def owner_transport(self):
        """``(extension, transport)`` of the one selected extension whose owner reminder transport counts now, or None.

        A transport counts only while its extension is ready, asked at each use, so while Telegram is not set up a
        reminder for the owner stays pending and visible exactly as it does on an installation that has no transport
        at all. The declaration itself is asked of every extension each time, so a status change needs no rebuild."""
        for extension in self.extensions:
            transport = extension.owner_notifications()
            if transport is not None and self.ready(extension.id):
                return extension, transport
        return None

    def _counted_source(self, ext_id, handler):
        """``handler`` with ``targets``, which makes new events, giving none while the extension does not count. The rest
        of the handler (its rows, what shows a stored event, its pointer and reference) stays as it was declared, so an
        event already stored stays visible. A handler with no ``targets``, or no handler at all, is returned as it is."""
        if not isinstance(handler, SourceHandler) or handler.targets is None:
            return handler
        targets = handler.targets

        def counted(*arguments, **options):
            return targets(*arguments, **options) if self.ready(ext_id) else []
        return replace(handler, targets=counted)

    @property
    def ids(self):
        return tuple(extension.id for extension in self.extensions)

    def storage(self):
        return tuple(contribution for extension in self.extensions for contribution in extension.storage())

    def catalog(self):
        return tuple(contribution for extension in self.extensions for contribution in extension.catalog())

    def history(self):
        return tuple(contribution for extension in self.extensions for contribution in extension.history())

    def workspace_types(self):
        return tuple(value for extension in self.extensions for value in extension.workspace_types())

    def item_kinds(self):
        return tuple(value for extension in self.extensions for value in extension.item_kinds())

    def operation_guards(self):
        return tuple(value for extension in self.extensions for value in extension.operation_guards())

    def note_derivations(self):
        return tuple(value for extension in self.extensions for value in extension.note_derivations())

    def instances(self):
        return MappingProxyType({extension.id: extension for extension in self.extensions})

    def mail_accounts(self):
        """The mail accounts every selected extension that counts wants the built-in engine to hold right now (plain
        dicts; ``bind_readiness``: an extension that is not ready is not asked). An extension whose hook fails contributes
        nothing this time and is named in the log; it never stops the others."""
        accounts = []
        for extension in self.extensions:
            if not self.ready(extension.id):
                continue
            try:
                found = tuple(extension.mail_accounts())
            except Exception:  # noqa: BLE001 - one extension's account read must not keep the engine from the rest
                LOGGER.warning("Extension %s could not list its mail accounts", extension.id)
                continue
            accounts.extend(dict(account) for account in found if isinstance(account, Mapping))
        return tuple(accounts)

    def routes(self):
        """``(owner, integration, agent)`` exact-key route maps. Core reserves its own routes: an extension may only
        register owner paths under ``root/integrations`` or ``root/extensions/<id>``, agent paths under ``agent/<id>`` and
        integration paths under its own slug, and two registrations of one key are refused."""
        owner, integration, agent = {}, {}, {}
        for extension in self.extensions:
            for route in extension.owner_routes():
                path = tuple(route.path)
                if not (path[:2] == ("root", "integrations") or path[:3] == ("root", "extensions", extension.id)) or len(path) < 3:
                    raise _invalid(f"Extension {extension.id} owner route {'/'.join(path)} is not in its reserved namespace")
                if (route.method, path) in owner:
                    raise _invalid(f"Duplicate owner route: {route.method} {'/'.join(path)}")
                owner[(route.method, path)] = route.handler
            for route in extension.integration_routes():
                key = (route.slug, route.method, tuple(route.path))
                if key in integration or not SOURCE_KEY.fullmatch(route.slug):
                    raise _invalid(f"Duplicate or invalid integration route: {route.slug}/{'/'.join(route.path)}")
                integration[key] = route.handler
            for route in extension.agent_routes():
                path = tuple(route.path)
                if path[:2] != ("agent", extension.id) or len(path) < 3:
                    raise _invalid(f"Extension {extension.id} agent route {'/'.join(path)} is not in its reserved namespace")
                if (route.method, path) in agent:
                    raise _invalid(f"Duplicate agent route: {'/'.join(path)}")
                agent[(route.method, path)] = route.handler
        return MappingProxyType(owner), MappingProxyType(integration), MappingProxyType(agent)

    def shell_assets(self):
        """The owner-readable list of enabled UI assets (``GET /api/root/extensions``); never configuration."""
        return {"extensions": [{"id": extension_id, "assets": {
            "scripts": [f"/extensions/{extension_id}/assets/{name}" for name in assets.scripts],
            "styles": [f"/extensions/{extension_id}/assets/{name}" for name in assets.styles]}}
            for extension_id, assets in self.assets.items()]}

    def asset_file(self, extension_id, name):
        """The regular file behind ``/extensions/<id>/assets/<name>``, or None. Only the declared file names of a
        selected extension are served, with no path traversal and no symlink out of the asset directory."""
        assets = self.assets.get(extension_id)
        if assets is None or name not in assets.names():
            return None
        root = assets.directory.resolve()
        path = (root / name).resolve()
        return path if path.parent == root and path.is_file() else None

    def install(self, runtime):
        """Install every selected extension once, in id order, on the open registry. Called by ``build_runtime``."""
        installed = []
        for extension in self.extensions:
            extension.install(runtime)
            installed.append(extension.id)
        return tuple(installed)


NO_EXTENSIONS = ExtensionSet(())
NO_SOURCES = NO_EXTENSIONS.sources


def _factory(entry, position):
    if not isinstance(entry, Mapping) or set(entry) - {"factory", "config"} or "factory" not in entry:
        raise _invalid(f"Extension entry {position} must be an object with a factory and an optional config")
    match = FACTORY.fullmatch(entry["factory"]) if isinstance(entry["factory"], str) else None
    config = entry.get("config", {})
    if match is None or not isinstance(config, Mapping):
        raise _invalid(f"Extension entry {position} names an invalid factory or configuration")
    return match.group(1), match.group(2), dict(config)


# An installation made before the Google Calendar extension was folded into ``google`` still names its factory; it is read as
# the ``google`` factory, so an old entry never stops a start or an update check.
RETIRED_FACTORIES = {("qorqut_google_calendar.extension", "create"): ("qorqut_google.extension", "create")}


def validate_entries(entries):
    """Structure of the installation ``extensions`` list: object entries, valid factory names, no repeats. No import.
    A retired factory name is read as the factory that replaced it, and dropped when that one is also listed."""
    if entries is None:
        return ()
    if not isinstance(entries, (list, tuple)):
        raise _invalid("The extensions setting must be a list")
    listed = [_factory(entry, position) for position, entry in enumerate(entries)]
    named = {(module_name, attribute) for module_name, attribute, _ in listed}
    seen, parsed = set(), []
    for module_name, attribute, config in listed:
        renamed = RETIRED_FACTORIES.get((module_name, attribute))
        if renamed is not None:
            if renamed in named or renamed in seen:
                continue
            module_name, attribute = renamed
        if (module_name, attribute) in seen:
            raise _invalid(f"Extension factory selected twice: {module_name}:{attribute}")
        seen.add((module_name, attribute))
        parsed.append((module_name, attribute, config))
    return tuple(parsed)


def select(entries=None, *, instances=None):
    """The process's extension selection.

    ``entries`` is the ``extensions`` list of the trusted installation configuration (absent means none); ``instances``
    is explicit Python injection of ready ``Extension`` objects (tests). Both can be given; ids must stay unique."""
    chosen = list(instances or ())
    for module_name, attribute, config in validate_entries(entries):
        try:
            factory = getattr(importlib.import_module(module_name), attribute)
        except (ImportError, AttributeError) as exc:
            raise _invalid(f"Selected extension {module_name}:{attribute} is not installed or has no such factory") from exc
        if not callable(factory):
            raise _invalid(f"Selected extension {module_name}:{attribute} is not callable")
        chosen.append(factory(config))
    return ExtensionSet(tuple(chosen)) if chosen else NO_EXTENSIONS


def installed_selection(configuration=None, *, instances=None):
    """``select`` over the trusted installation configuration (``None`` reads the process's own)."""
    if configuration is None:
        from qorqut.installation import installation_config
        configuration = installation_config() or {}
    return select(configuration.get("extensions"), instances=instances)


def arrange(steps, stop_order, declarations, make_step):
    """Insert extension lifecycle steps at their named anchors; returns the new ``(steps, stop_order)``.

    ``make_step(declaration)`` builds the ``ServiceStep``. Anchors may name core steps or another selected extension;
    names must be new, and declarations keep their order ahead of a shared anchor."""
    steps, stop_order = list(steps), list(stop_order)
    declarations = tuple(declarations)
    names = {step.name for step in steps} | set(stop_order)
    for declaration in declarations:
        if declaration.name in names:
            raise _invalid(f"Duplicate lifecycle step: {declaration.name}")
        names.add(declaration.name)

    def ordered(initial, attribute):
        result, pending = list(initial), list(declarations)
        available = set(initial) | {item.name for item in declarations}
        for item in pending:
            if getattr(item, attribute) not in available:
                raise _invalid(f"Service {item.name} names an unknown anchor: {getattr(item, attribute)}")
        while pending:
            remaining = []
            for item in pending:
                anchor = getattr(item, attribute)
                if anchor in result:
                    result.insert(result.index(anchor), item.name)
                else:
                    remaining.append(item)
            if len(remaining) == len(pending):
                raise _invalid(f"Cyclic lifecycle anchors for {attribute}")
            pending = remaining
        return result

    start_names = ordered([step.name for step in steps], 'start_before')
    stop_names = ordered(stop_order, 'stop_before')
    by_name = {step.name: step for step in steps}
    by_name.update((item.name, make_step(item)) for item in declarations)
    return tuple(by_name[name] for name in start_names), tuple(stop_names)
