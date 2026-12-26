"""The host's trusted composition of one target store: contributions in, one frozen ``Assembly`` out.

Registration is single-threaded code in this package, finished before any ``Database`` exists; nothing reachable
from HTTP, MCP or a worker can add a contribution. The host assembler refuses a duplicate contribution itself (the
engine's builder refuses them again), then the engine freezes the result, requiring the mandatory hooks, validating the
schema it describes and computing the target identity that ``open_existing`` compares with the stored one.

Opening and initialising are separate on purpose. ``open_database`` only validates an already initialised store at the
instance's database path. ``initialize_empty_target`` is the explicit entrypoint synthetic checks and a reviewed
empty-instance setup call; the service, ``build_runtime`` and the host commands never do."""

from __future__ import annotations

from qorqut_operations.authority import storage_contribution as authority_storage
from qorqut_operations.background import storage_contribution as background_storage
from qorqut_operations.inbox_nudges import storage_contribution as inbox_nudges_storage
from qorqut_operations.projects.links import storage_contribution as project_links_storage
from qorqut_operations.signoffs.service import storage_contribution as signoff_storage
from qorqut_operations.signoffs.reports import storage_contribution as signoff_reports_storage
from qorqut_operations.signoffs.about import storage_contribution as signoff_about_storage
from qorqut_operations.timeline.schema import storage_contribution as timeline_storage
from qorqut_operations.signoffs.sources import storage_contribution as signoff_sources_storage
from qorqut_operations.storage.assembly import (Assembly, AssemblyBuilder, AssemblyError, CONTRIBUTION_TYPES,
                                                FileEffectContribution, RecordEffectContribution,
                                                TransactionContribution)
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.core_schema import CORE_SCHEMA
from qorqut_operations.storage.specs import CORE_TABLES
from qorqut_operations.document_history.lifecycle import DocumentLifecycle, RESOURCE_TYPE as DOCUMENTS
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.list_indexes import storage_contribution as list_index_storage
from qorqut_operations.storage.queue_indexes import storage_contribution as queue_index_storage

from qorqut.extensions import NO_EXTENSIONS
from qorqut.agentic.inbox_schema import storage_contribution as agentic_inbox_storage
from qorqut.instance_paths import InstancePaths
from qorqut.native_chat.schema import storage_contribution as native_chat_storage
from qorqut.overseer.schema import storage_contribution as overseer_storage
from qorqut.reminders.schema import storage_contribution as reminders_storage
from qorqut.reminders.defaults import storage_contribution as browser_cleanup_storage
from qorqut.storage import history
from .timeline_deliveries import storage_contribution as timeline_deliveries_storage
from .inbox_deliveries import storage_contribution as inbox_deliveries_storage
from .calendar_event_tasks import storage_contribution as calendar_event_tasks_storage
from .public_ids import storage_contribution as public_ids_storage
from .outbound_attempts import storage_contribution as outbound_attempts_storage
from .compactions import storage_contribution as compactions_storage
from .installed_extensions import storage_contribution as installed_extensions_storage
from .extension_deliveries import storage_contribution as extension_deliveries_storage
from qorqut.experience.schema import storage_contribution as experience_storage
from qorqut.watcher.schema import storage_contribution as watcher_storage
from qorqut.workflow_runs.schema import storage_contribution as workflow_runs_storage
from qorqut.schedules.schema import storage_contribution as schedules_storage
from qorqut.sessions.public_acts import storage_contribution as public_acts_storage
from qorqut.sessions.schema import storage_contribution as sessions_storage
from qorqut_operations.storage.record_moves import storage_contribution as record_moves_storage
from .attention import storage_contribution as attention_storage
from .records import HostRecordEffects
from . import retired_storage
from .schema import storage_contributions
from .transactions import inbox_finalizers, require_change_feed

TARGET_NAME = "qorqut-v1.2"
TARGET_VERSION = 1


class HostComposition:
    """Collects contributions, refusing a repeated owner or table before the engine builder sees it."""

    def __init__(self, *, target_name=TARGET_NAME, target_version=TARGET_VERSION, core_schema=CORE_SCHEMA, core_tables=CORE_TABLES):
        self._builder = AssemblyBuilder(target_name=target_name, target_version=target_version, core_schema=core_schema,
                                        core_tables=core_tables)
        self._owners: set[tuple[type, str]] = set()
        self._tables: set[str] = set()

    def add(self, contribution) -> HostComposition:
        kind = type(contribution)
        if kind not in CONTRIBUTION_TYPES:
            raise AssemblyError("Only typed contributions made by trusted assembly code can be registered")
        key = (kind, contribution.owner)
        if key in self._owners:
            raise AssemblyError(f"Duplicate host contribution: {kind.__name__} for owner {contribution.owner}")
        for name in getattr(contribution, "tables", ()):
            if name in self._tables:
                raise AssemblyError(f"Duplicate host table ownership: {name}")
            self._tables.add(name)
        self._owners.add(key)
        self._builder.add(contribution)
        return self

    def freeze(self) -> Assembly:
        return self._builder.freeze()


def host_contributions(change_feed, extensions=NO_EXTENSIONS, tables=()):
    """Every contribution of the retained host domains, in registration order, then the selected extensions' own (their
    tables, triggers and indexes sit on the host tables they reference, so they come last and in id order) together with the
    frozen storage of a retired extension that ``tables`` carries (``retired_storage``, in the place its id gives it), then
    the rest of ``tables``: what the store records of extension tables (``extension_tables.recorded``), empty for a store
    without that record. The Operations engine owns the Signoff,
    routine, job and neutral Context relationship/review tables; its Signoff and background machinery state the host
    tables they read (``inbox_changes``, ``documents``) as required-table contributions, checked when the store is
    composed, initialised and validated. The inbox nudge engine owns its three tables and reads ``inbox_events`` and
    ``inbox_deliveries``. Optional connector storage is contributed only by selected extensions."""
    selected, tables = retired_storage.storage_of(extensions, tables)
    return (authority_storage(), signoff_sources_storage(), signoff_reports_storage(), signoff_about_storage(), timeline_storage(), *storage_contributions(), signoff_storage(), project_links_storage(), background_storage(), native_chat_storage(),
            inbox_nudges_storage(), timeline_deliveries_storage(), inbox_deliveries_storage(), calendar_event_tasks_storage(), outbound_attempts_storage(), record_moves_storage(), public_ids_storage(), compactions_storage(), experience_storage(), workflow_runs_storage(), schedules_storage(), sessions_storage(), public_acts_storage(), watcher_storage(), attention_storage(), reminders_storage(), browser_cleanup_storage(), agentic_inbox_storage(), overseer_storage(), installed_extensions_storage(), extension_deliveries_storage(),
            FileEffectContribution("documents", {DOCUMENTS: DocumentLifecycle()}, history.RECEIPTS),
            RecordEffectContribution("records", HostRecordEffects()),
            TransactionContribution("inbox", finalizers=inbox_finalizers(extensions.sources)),
            TransactionContribution("change-feed", change_publisher=require_change_feed(change_feed)),
            queue_index_storage(),
            list_index_storage(),
            *selected,
            *tables)


def host_assembly(change_feed, extensions=NO_EXTENSIONS, tables=()) -> Assembly:
    """The frozen assembly of the retained host, the selected extensions and the store's recorded extension tables
    (``tables``, from ``extension_tables.recorded``). ``change_feed`` is the process's one ``ChangeFeed``. The selected
    storage is part of the target fingerprint, so a store prepared for another extension set is refused when it is
    opened. Every place that opens an existing store passes what that store records."""
    composition = HostComposition()
    for contribution in host_contributions(change_feed, extensions, tables=tables):
        composition.add(contribution)
    return composition.freeze()


def require_selected_storage(assembly: Assembly, extensions, *, tables) -> None:
    """Refuse an opened store whose extension storage is not the selected extensions' own (with the frozen storage of a
    retired extension that the store carries, ``retired_storage``) and the store's recorded tables: the same owner names are
    not enough, so the ordered owner/DDL entries, table specifications, immutable columns and required table / lifecycle
    metadata of that storage and then ``tables`` must be the ones this
    assembly carries, and it may carry no other non-core owner, table or immutable column. A deliberately incomplete
    core assembly (isolated checks) is judged by the same rule."""
    core = host_assembly(assembly.change_publisher, NO_EXTENSIONS)
    selected, rest = retired_storage.storage_of(extensions, tables)
    expected = (*selected, *rest)
    core_owners = {owner for owner, _ in core.schema}
    entries = [(owner, tuple(statements)) for owner, statements in assembly.schema if owner not in core_owners]
    tables = {name for item in expected for name in item.tables}
    immutable = {name for item in expected for name in item.immutable_fields}
    valid = (entries == [(item.owner, tuple(item.schema)) for item in expected]
             and set(assembly.tables) - set(core.tables) == tables
             and set(assembly.immutable_fields) - set(core.immutable_fields) == immutable)
    for item in expected:
        valid = valid and all(assembly.tables.get(name) == spec for name, spec in item.tables.items())
        valid = valid and all(assembly.immutable_fields.get(name) == fields for name, fields in item.immutable_fields.items())
        valid = valid and item.required_lifecycles <= assembly.required_lifecycles
        valid = valid and all(item.owner in assembly.required_tables.get(name, ()) for name in item.required_tables)
    if not valid:
        raise DomainError("invalid_configuration", "The database was not opened for the selected extension set")


def require_additive_registrations(assembly: Assembly, extensions, core_validators) -> None:
    """Refuse a selected extension that would replace core behavior instead of adding to it: a package validator for a plugin
    core already validates (``core_validators``), an inbox source keyed like a core table or source, or a typed reference
    named like a core item kind. Core's own vocabulary decides: its assembly tables and inbox source / item tables."""
    from qorqut.inbox.events import FOCUS_SOURCE_TABLES, ITEM_TYPES
    from qorqut.inbox.service import SOURCES
    from qorqut_operations.inbox import THREAD_SOURCES, visible_types
    from qorqut_operations.storage.inventory import compile_target
    from qorqut.agentic.inbox import SOURCE as AGENTIC_CHANGES
    core_sources = {*compile_target(host_assembly(assembly.change_publisher, NO_EXTENSIONS)).columns, *SOURCES, *THREAD_SOURCES,
                    *ITEM_TYPES, *FOCUS_SOURCE_TABLES.values(), AGENTIC_CHANGES}
    core_kinds = {*visible_types(ITEM_TYPES).values(), *FOCUS_SOURCE_TABLES, "project"}
    replaced = sorted(set(extensions.package_validators) & set(core_validators))
    if replaced:
        raise DomainError("invalid_installation", "An extension cannot replace a core package validator: " + ", ".join(replaced))
    for key in extensions.sources.sources:
        handler = extensions.sources.get(key)
        if key in core_sources or handler.item_type in core_kinds:
            raise DomainError("invalid_installation", f"An extension source cannot replace a core source or item kind: {key}")


def open_database(paths: InstancePaths, assembly: Assembly) -> Database:
    """Validate the initialised target store at ``paths.database``; creates and converts nothing."""
    return Database(paths.database, assembly=assembly).open_existing()


def initialize_empty_target(paths: InstancePaths, assembly: Assembly, extensions=NO_EXTENSIONS) -> Database:
    """Explicitly create an empty target store at ``paths.database`` (isolated synthetic instances and tests, and ``qorqut.bootstrap.initialize``, the one fresh-instance initializer)."""
    database = Database(paths.database, assembly=assembly).initialize_target()
    from qorqut.operations_history.composition import history_for
    history_for(database, paths, extensions.history()).initialize()
    return database
