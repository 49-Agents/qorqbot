from __future__ import annotations

from functools import partial

from qorqut_operations import authority, background, inbox_nudges
from qorqut_operations.contracts import DomainError
from qorqut_operations.document_history.lifecycle import DocumentLifecycle, RESOURCE_TYPE as DOCUMENTS
from qorqut_operations.projects import links as project_links
from qorqut_operations.signoffs import (about as signoff_about, reports as signoff_reports, service as signoffs,
                                        sources as signoff_sources)
from qorqut_operations.storage import list_indexes, queue_indexes, record_moves
from qorqut_operations.storage.assembly import (Assembly, AssemblyBuilder, AssemblyError, CONTRIBUTION_TYPES,
                                                FileEffectContribution, RecordEffectContribution, TransactionContribution)
from qorqut_operations.storage.core_schema import CORE_SCHEMA
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.specs import CORE_TABLES
from qorqut_operations.timeline import schema as timeline

from qorqut.agentic import inbox_schema as agentic_inbox
from qorqut.experience import schema as experience
from qorqut.extensions import NO_EXTENSIONS
from qorqut.inbox.events import FOCUS_SOURCE_TABLES, ITEM_TYPES, finalize_events
from qorqut.instance_paths import InstancePaths
from qorqut.native_chat import schema as native_chat
from qorqut.overseer import schema as overseer
from qorqut.reminders import defaults as browser_cleanup, schema as reminders
from qorqut.schedules import schema as schedules
from qorqut.sessions import public_acts, schema as sessions
from qorqut.storage import history
from qorqut.watcher import schema as watcher
from qorqut.workflow_runs import schema as workflow_runs
from . import (attention, calendar_event_tasks, compactions, extension_deliveries, inbox_deliveries, installed_extensions,
               outbound_attempts, public_ids, retired_storage, timeline_deliveries)
from .records import HostRecordEffects
from .schema import storage_contributions
from .transactions import require_change_feed

TARGET_NAME = "qorqut-v1.2"
TARGET_VERSION = 1


class HostComposition:
    def __init__(self, *, target_name=TARGET_NAME, target_version=TARGET_VERSION, core_schema=CORE_SCHEMA,
                 core_tables=CORE_TABLES):
        self._builder = AssemblyBuilder(target_name=target_name, target_version=target_version, core_schema=core_schema,
                                        core_tables=core_tables)
        self._owners, self._tables = set(), set()

    def add(self, contribution) -> HostComposition:
        kind = type(contribution)
        if kind not in CONTRIBUTION_TYPES:
            raise AssemblyError("Only typed contributions made by trusted assembly code can be registered")
        if (kind, contribution.owner) in self._owners:
            raise AssemblyError(f"Duplicate host contribution: {kind.__name__} for owner {contribution.owner}")
        for name in getattr(contribution, "tables", ()):
            if name in self._tables:
                raise AssemblyError(f"Duplicate host table ownership: {name}")
            self._tables.add(name)
        self._owners.add((kind, contribution.owner))
        self._builder.add(contribution)
        return self

    def freeze(self) -> Assembly:
        return self._builder.freeze()


def host_contributions(change_feed, extensions=NO_EXTENSIONS, tables=()):
    """All contributions in the order that is part of the target's digest.

    ``tables`` is what the store records (``extension_tables.recorded``)."""
    selected, recorded = retired_storage.storage_of(extensions, tables)
    finalizer = partial(finalize_events, sources=extensions.sources) if extensions.sources else finalize_events
    return (
        *(owner.storage_contribution() for owner in (authority, signoff_sources, signoff_reports, signoff_about, timeline)),
        *storage_contributions(),
        *(owner.storage_contribution() for owner in (
            signoffs, project_links, background, native_chat, inbox_nudges, timeline_deliveries, inbox_deliveries,
            calendar_event_tasks, outbound_attempts, record_moves, public_ids, compactions, experience, workflow_runs,
            schedules, sessions, public_acts, watcher, attention, reminders, browser_cleanup, agentic_inbox, overseer,
            installed_extensions, extension_deliveries)),
        FileEffectContribution("documents", {DOCUMENTS: DocumentLifecycle()}, history.RECEIPTS),
        RecordEffectContribution("records", HostRecordEffects()),
        TransactionContribution("inbox", finalizers=(finalizer,)),
        TransactionContribution("change-feed", change_publisher=require_change_feed(change_feed)),
        queue_indexes.storage_contribution(), list_indexes.storage_contribution(),
        *selected, *recorded)


def host_assembly(change_feed, extensions=NO_EXTENSIONS, tables=()) -> Assembly:
    composition = HostComposition()
    for contribution in host_contributions(change_feed, extensions, tables=tables):
        composition.add(contribution)
    return composition.freeze()


def require_selected_storage(assembly: Assembly, extensions, *, tables) -> None:
    """Refuses an assembly whose storage beyond the core is not exactly that of ``extensions`` and ``tables``."""
    core = host_assembly(assembly.change_publisher, NO_EXTENSIONS)
    selected, recorded = retired_storage.storage_of(extensions, tables)
    expected = (*selected, *recorded)
    core_owners = {owner for owner, _ in core.schema}

    def matches(kind):
        carried, declared = getattr(assembly, kind), [item for each in expected for item in getattr(each, kind).items()]
        return (carried.keys() - getattr(core, kind).keys() == {name for name, _ in declared}
                and all(carried.get(name) == value for name, value in declared))

    if not ([(owner, tuple(statements)) for owner, statements in assembly.schema if owner not in core_owners]
            == [(item.owner, tuple(item.schema)) for item in expected]
            and matches("tables") and matches("immutable_fields")
            and all(item.required_lifecycles <= assembly.required_lifecycles
                    and all(item.owner in assembly.required_tables.get(name, ()) for name in item.required_tables)
                    for item in expected)):
        raise DomainError("invalid_configuration", "The database was not opened for the selected extension set")


def require_additive_registrations(assembly: Assembly, extensions, core_validators) -> None:
    """Refuses an extension that would replace a package validator, an inbox source or an item kind of the core."""
    from qorqut.agentic.inbox import SOURCE as AGENTIC_CHANGES
    from qorqut.inbox.service import SOURCES
    from qorqut_operations.inbox import THREAD_SOURCES, visible_types
    from qorqut_operations.storage.inventory import compile_target
    replaced = sorted(set(extensions.package_validators) & set(core_validators))
    if replaced:
        raise DomainError("invalid_installation", "An extension cannot replace a core package validator: " + ", ".join(replaced))
    core = compile_target(host_assembly(assembly.change_publisher, NO_EXTENSIONS))
    core_sources = {*core.columns, *SOURCES, *THREAD_SOURCES, *ITEM_TYPES, *FOCUS_SOURCE_TABLES.values(), AGENTIC_CHANGES}
    core_kinds = {*visible_types(ITEM_TYPES).values(), *FOCUS_SOURCE_TABLES, "project"}
    for key in extensions.sources.sources:
        if key in core_sources or extensions.sources.get(key).item_type in core_kinds:
            raise DomainError("invalid_installation", f"An extension source cannot replace a core source or item kind: {key}")


def open_database(paths: InstancePaths, assembly: Assembly) -> Database:
    """Opens the initialised store at ``paths.database``; creates nothing."""
    return Database(paths.database, assembly=assembly).open_existing()


def initialize_empty_target(paths: InstancePaths, assembly: Assembly, extensions=NO_EXTENSIONS) -> Database:
    from qorqut.operations_history.composition import history_for
    database = Database(paths.database, assembly=assembly).initialize_target()
    history_for(database, paths, extensions.history()).initialize()
    return database
