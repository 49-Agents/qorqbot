"""The host objects behind the hook fields:

* change publisher: ``capture(connection)`` inside the writing transaction; ``publish_commit(captured=, operation=, project_id=,
  wrote=)`` after the commit, with ``touched_tables=`` when an optional ``watched_tables()`` names tables that changed.
* receipt history: ``capture_receipt(uow, receipt, plan)`` in the transaction that marks a file receipt applied.
* resource lifecycle, by resource type: ``applying``, ``conflicted``, ``applied`` and ``released``, each ``(uow, resource)``.
* record hooks: ``apply_effect(context, plan, change, uow, repository, key, values)`` returns the rows it wrote or None for the
  generic path; ``force_revision(plan, change)``; ``record_applied(uow, plan, table, before, after, *, actor_id=None)``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import hashlib
import re
from types import MappingProxyType
from typing import Any

from qorqut_operations.contracts import canonical_bytes
from qorqut_operations.storage.core_schema import CORE_SCHEMA
from qorqut_operations.storage.specs import CORE_IMMUTABLE_FIELDS, CORE_TABLES, TableSpec

OWNER = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
TABLE_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
CORE_OWNER = "operations"
RESERVED_TABLES = frozenset({"change_sequences", "target_identity"})
ChangePublisher = ReceiptHistory = ResourceLifecycle = RecordEffectHooks = Any


class AssemblyError(ValueError):
    """The composition itself is wrong; never raised for a request."""


def require(valid, message):
    if not valid:
        raise AssemblyError(message)


def _check_owner(contribution):
    require(isinstance(contribution.owner, str) and OWNER.fullmatch(contribution.owner),
            "A contribution requires a lowercase owner name")


def _check_methods(value, kind, *names):
    missing = [name for name in names if not callable(getattr(value, name, None))]
    require(not missing, f"{kind} must provide {', '.join(missing)}")


def _named(name):
    return isinstance(name, str) and TABLE_NAME.fullmatch(name)


def _set(contribution, **values):
    for name, value in values.items():
        object.__setattr__(contribution, name, value)


@dataclass(frozen=True)
class StorageContribution:
    owner: str
    tables: Mapping[str, TableSpec] = field(default_factory=dict)
    immutable_fields: Mapping[str, frozenset[str]] = field(default_factory=dict)
    schema: tuple[str, ...] = ()
    # Called with a read-only connection when a store is opened.
    validators: tuple[Callable[[Any], None], ...] = ()
    required_lifecycles: frozenset[str] = frozenset()
    required_tables: frozenset[str] = frozenset()

    def __post_init__(self):
        _check_owner(self)
        tables = dict(self.tables)
        require(all(_named(name) and isinstance(spec, TableSpec) for name, spec in tables.items()),
                "Tables require a plain name and a TableSpec")
        reserved = sorted(RESERVED_TABLES & tables.keys())
        require(self.owner == CORE_OWNER or not reserved, f"Table reserved by the engine: {', '.join(reserved)}")
        for name, message in (("required_lifecycles", "Required lifecycles are resource type names"),
                              ("required_tables", "Required tables are plain table names")):
            given = getattr(self, name)
            names = frozenset(given)
            require(not isinstance(given, str) and all(map(_named, names)), message)
            _set(self, **{name: names})
        require(not self.required_tables & tables.keys(), "A contribution cannot require a table it owns")
        immutable = {name: frozenset(columns) for name, columns in dict(self.immutable_fields).items()}
        require(immutable.keys() <= tables.keys(), "Immutable columns can only be declared by the table's own contribution")
        schema, validators = tuple(self.schema), tuple(self.validators)
        require(all(isinstance(statement, str) and statement.strip() for statement in schema),
                "Schema statements must be non-empty SQL strings")
        require(all(map(callable, validators)), "Schema validators must be callable")
        _set(self, tables=MappingProxyType(tables), immutable_fields=MappingProxyType(immutable), schema=schema, validators=validators)


@dataclass(frozen=True)
class TransactionContribution:
    owner: str
    # Called with the unit of work before each commit; a failure rolls it back.
    finalizers: tuple[Callable[[Any], None], ...] = ()
    change_publisher: ChangePublisher | None = None

    def __post_init__(self):
        _check_owner(self)
        finalizers = tuple(self.finalizers)
        require(all(map(callable, finalizers)), "Finalizers must be callable")
        require(len(set(map(id, finalizers))) == len(finalizers), "A finalizer can be registered only once")
        if self.change_publisher is not None:
            _check_methods(self.change_publisher, "Change publisher", "capture", "publish_commit")
        _set(self, finalizers=finalizers)


@dataclass(frozen=True)
class FileEffectContribution:
    owner: str
    lifecycles: Mapping[str, ResourceLifecycle] = field(default_factory=dict)
    receipt_history: ReceiptHistory | None = None

    def __post_init__(self):
        _check_owner(self)
        lifecycles = dict(self.lifecycles)
        for name, lifecycle in lifecycles.items():
            require(_named(name), "Resource lifecycles are keyed by resource type")
            _check_methods(lifecycle, f"Lifecycle for {name}", "applying", "conflicted", "applied", "released")
        if self.receipt_history is not None:
            _check_methods(self.receipt_history, "Receipt history", "capture_receipt")
        _set(self, lifecycles=MappingProxyType(lifecycles))


@dataclass(frozen=True)
class RecordEffectContribution:
    owner: str
    hooks: RecordEffectHooks

    def __post_init__(self):
        _check_owner(self)
        _check_methods(self.hooks, "Record effect hooks", "apply_effect", "force_revision", "record_applied")
        tracked = getattr(self.hooks, "tracked_tables", None)
        require(isinstance(tracked, (set, frozenset)) and all(isinstance(name, str) for name in tracked),
                "Record effect hooks must name their tracked tables")


CONTRIBUTION_TYPES = (StorageContribution, TransactionContribution, FileEffectContribution, RecordEffectContribution)


@dataclass(frozen=True)
class SchemaTarget:
    name: str
    version: int
    digest: str


_FROZEN_BY_BUILDER = object()


@dataclass(frozen=True)
class Assembly:
    target: SchemaTarget
    owners: tuple[str, ...]
    tables: Mapping[str, TableSpec]
    immutable_fields: Mapping[str, frozenset[str]]
    schema: tuple[tuple[str, tuple[str, ...]], ...]
    validators: tuple[Callable[[Any], None], ...]
    finalizers: tuple[Callable[[Any], None], ...]
    change_publisher: ChangePublisher | None
    lifecycles: Mapping[str, ResourceLifecycle]
    required_lifecycles: frozenset[str]
    # Table -> the owners that require it.
    required_tables: Mapping[str, tuple[str, ...]]
    receipt_history: ReceiptHistory
    record_hooks: RecordEffectHooks
    _origin: object = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        require(self._origin is _FROZEN_BY_BUILDER, "An Assembly can only be produced by AssemblyBuilder.freeze")


def _each(contributions, name):
    return [value for item in contributions for value in getattr(item, name)]


def _given(contributions, name):
    return [value for item in contributions if (value := getattr(item, name)) is not None]


class AssemblyBuilder:
    """``core_schema`` and ``core_tables`` are given only by an offline upgrade that composes an earlier release."""

    def __init__(self, *, target_name: str, target_version: int, core_schema: tuple[str, ...] = CORE_SCHEMA,
                 core_tables=CORE_TABLES):
        require(isinstance(target_name, str) and OWNER.fullmatch(target_name), "The target schema needs an explicit lowercase name")
        require(type(target_version) is int and target_version > 0, "The target schema needs an explicit positive version")
        self._name, self._version, self._frozen = target_name, target_version, False
        self._storage, self._transactions, self._files, self._records = [], [], [], []
        self.add(StorageContribution(CORE_OWNER, core_tables, CORE_IMMUTABLE_FIELDS, core_schema))

    @property
    def frozen(self) -> bool:
        return self._frozen

    def add(self, contribution) -> AssemblyBuilder:
        require(not self._frozen, "Assembly is frozen; contributions are registered before the service starts")
        kind = type(contribution)
        require(kind in CONTRIBUTION_TYPES, "Only typed contributions made by trusted assembly code can be registered")
        group = {StorageContribution: self._storage, TransactionContribution: self._transactions,
                 FileEffectContribution: self._files, RecordEffectContribution: self._records}[kind]
        require(all(earlier.owner != contribution.owner for earlier in group),
                f"{kind.__name__} already registered for owner {contribution.owner}")
        if group is self._storage:
            taken = sorted(contribution.tables.keys() & _each(group, "tables"))
            require(not taken, f"Table already owned by another contribution: {', '.join(taken)}")
        elif group is self._transactions:
            require(contribution.change_publisher is None or not _given(group, "change_publisher"),
                    "Only one change publisher can be registered")
            require(not {*map(id, contribution.finalizers)} & {*map(id, _each(group, "finalizers"))},
                    "A finalizer can be registered only once")
        elif group is self._files:
            taken = sorted(contribution.lifecycles.keys() & _each(group, "lifecycles"))
            require(not taken, f"Lifecycle already registered for resource type: {', '.join(taken)}")
            require(contribution.receipt_history is None or not _given(group, "receipt_history"),
                    "Only one receipt history can be registered")
        else:
            require(not group, "Only one set of record effect hooks can be registered")
        group.append(contribution)
        return self

    def freeze(self) -> Assembly:
        require(not self._frozen, "Assembly is already frozen")
        storage, histories = self._storage, _given(self._files, "receipt_history")
        require(histories, "Required hook missing: file receipts need a domain receipt history")
        require(self._records, "Required hook missing: prepared-record application needs record effect hooks")
        lifecycles = {name: value for item in self._files for name, value in item.lifecycles.items()}
        required = frozenset(_each(storage, "required_lifecycles"))
        absent = sorted(required - lifecycles.keys())
        require(not absent, "Required hook missing: resource lifecycle for " + ", ".join(absent))
        tables = {name: spec for item in storage for name, spec in item.tables.items()}
        immutable = {name: columns for item in storage for name, columns in item.immutable_fields.items()}
        needed = {name: tuple(item.owner for item in storage if name in item.required_tables)
                  for name in sorted(set(_each(storage, "required_tables")))}
        unowned = [f"{name} (needed by {', '.join(owners)})" for name, owners in needed.items() if name not in tables]
        require(not unowned, "Required table has no table specification: " + "; ".join(unowned))
        digest = hashlib.sha256(canonical_bytes({
            "name": self._name, "version": self._version,
            "owners": [{"owner": item.owner, "schema": item.schema} for item in storage],
            "tables": {name: [spec.keys, spec.scope_column, spec.mutable, spec.revision_column] for name, spec in tables.items()},
            "immutable_fields": {name: sorted(columns) for name, columns in immutable.items()}})).hexdigest()
        self._frozen = True
        everyone = (*storage, *self._transactions, *self._files, *self._records)
        return Assembly(
            target=SchemaTarget(self._name, self._version, digest), owners=tuple(dict.fromkeys(item.owner for item in everyone)),
            tables=MappingProxyType(tables), immutable_fields=MappingProxyType(immutable),
            schema=tuple((item.owner, item.schema) for item in storage), validators=tuple(_each(storage, "validators")),
            finalizers=tuple(_each(self._transactions, "finalizers")),
            change_publisher=next(iter(_given(self._transactions, "change_publisher")), None),
            lifecycles=MappingProxyType(lifecycles), required_lifecycles=required, required_tables=MappingProxyType(needed),
            receipt_history=histories[0], record_hooks=self._records[0].hooks, _origin=_FROZEN_BY_BUILDER)
