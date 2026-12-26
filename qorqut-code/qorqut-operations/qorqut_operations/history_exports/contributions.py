from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
import json
import re
from types import MappingProxyType
from typing import Any

from .fields import Arr, Boolean, FieldType, Integer, Obj, Real, Text, named, require

EXPORTED = "exported"
REPRESENTED = "represented"
TECHNICAL_EXCLUDED = "technical_excluded"
PRIVATE_EXCLUDED = "private_excluded"
SEPARATE_HISTORY = "separate_history"
EXCLUSIONS = (REPRESENTED, TECHNICAL_EXCLUDED, PRIVATE_EXCLUDED, SEPARATE_HISTORY)
CLASSIFICATIONS = (EXPORTED, *EXCLUSIONS)

OWNER = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
MECHANISM = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
MAXIMUM_REASON = 240
MAXIMUM_SHARD_HEX = 3


def quoted(name):
    require(named(name), "Identifiers are lowercase names")
    return f'"{name}"'


@dataclass(frozen=True)
class RowRequest:
    table: str
    columns: tuple[str, ...]

    def select(self, uow: Any, where: str = "", parameters: Iterable[Any] = ()) -> list[dict[str, Any]]:
        """``where`` goes into the SQL as it is: only the source code of a selector may supply it."""
        table = quoted(self.table)
        sql = f"SELECT {', '.join(f'{table}.{quoted(name)}' for name in self.columns)} FROM {table}"
        rows = uow.connection.execute(f"{sql} WHERE {where}" if where else sql, tuple(parameters))
        return [dict(zip(self.columns, row)) for row in rows]


Selector = Callable[[Any, RowRequest], Iterable[Mapping[str, Any]]]
Projector = Callable[[Any], Any]


def declared_json(schema: FieldType) -> Projector:
    """Projects JSON text: undeclared properties are dropped at any depth, absent ones become ``None``."""
    require(isinstance(schema, (Obj, Arr)), "declared_json needs an object or array schema")

    def keep(kind, value):
        if isinstance(kind, Obj) and isinstance(value, Mapping):
            return {name: keep(child, value.get(name)) for name, child in kind.fields.items()}
        if isinstance(kind, Arr) and isinstance(value, list):
            return [keep(kind.item, item) for item in value]
        return value

    def project(raw):
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise TypeError("A JSON column holds text")
        return keep(schema, json.loads(raw))

    return project


@dataclass(frozen=True)
class StructuredField:
    """``project`` turns the raw stored value into what ``schema`` declares; anything else fails the export."""

    schema: FieldType
    project: Projector

    def __post_init__(self):
        require(isinstance(self.schema, (Obj, Arr)), "A structured field declares an object or array schema")
        require(callable(self.project), "A structured field requires a projector")


@dataclass(frozen=True)
class TableExport:
    """``selector`` returns the exportable rows with exactly ``source_columns``; without one every row is exported.
    ``shard_hex`` is how many leading hex digits of the key's SHA-256 name a row's file (0: one file for the table)."""

    table: str
    columns: Mapping[str, FieldType]
    key: tuple[str, ...]
    structured: Mapping[str, StructuredField] = field(default_factory=dict)
    selector: Selector | None = None
    shard_hex: int = 0

    def __post_init__(self):
        table = self.table
        require(named(table), "An exported table needs a lowercase table name")
        require(isinstance(self.columns, Mapping) and self.columns, f"Table {table} declares exact scalar columns")
        for name, kind in self.columns.items():
            require(named(name), f"Table {table} has an invalid column name")
            require(isinstance(kind, (Text, Integer, Real, Boolean)),
                    f"Column {table}.{name} must be a scalar type; a structured column needs a projector")
        require(isinstance(self.structured, Mapping), f"Table {table} structured fields are a mapping")
        for name, projection in self.structured.items():
            require(named(name), f"Table {table} has an invalid structured column name")
            require(name not in self.columns, f"Column {table}.{name} is declared as scalar and structured")
            require(isinstance(projection, StructuredField),
                    f"Structured column {table}.{name} requires a StructuredField")
        key = () if isinstance(self.key, str) else tuple(self.key)
        require(key and len({*key}) == len(key), f"Table {table} needs a stable ordered key of distinct columns")
        for name in key:
            require(isinstance(self.columns.get(name), (Text, Integer)),
                    f"Key column {table}.{name} must be a declared text or integer column")
        require(self.selector is None or callable(self.selector), f"Table {table} selector must be callable")
        require(type(self.shard_hex) is int and 0 <= self.shard_hex <= MAXIMUM_SHARD_HEX,
                f"Table {table} sharding is 0 to {MAXIMUM_SHARD_HEX} hex digits")
        for name in ("columns", "structured"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        object.__setattr__(self, "key", key)

    @property
    def source_columns(self) -> tuple[str, ...]:
        return tuple(sorted((*self.columns, *self.structured)))


@dataclass(frozen=True)
class TableClassification:
    """Why a table is not exported. ``canonical`` names the exported table of a represented one, or the mechanism that
    keeps a separate history."""

    table: str
    kind: str
    reason: str
    canonical: str | None = None

    def __post_init__(self):
        require(named(self.table), "A classification needs a lowercase table name")
        at, owner = f"Table {self.table}:", self.canonical
        require(self.kind in EXCLUSIONS, f"{at} classification must be one of {', '.join(EXCLUSIONS)}; "
                                         "an exported table is declared by a TableExport")
        require(isinstance(self.reason, str) and self.reason.strip() and len(self.reason) <= MAXIMUM_REASON,
                f"{at} an exclusion needs a short reason")
        if self.kind == REPRESENTED:
            require(named(owner) and owner != self.table,
                    f"{at} a represented table names its canonical exported table")
        elif self.kind == SEPARATE_HISTORY:
            require(isinstance(owner, str) and MECHANISM.fullmatch(owner),
                    f"{at} a separate-history table names its history mechanism")
        else:
            require(owner is None, f"{at} {self.kind} has no canonical owner")


@dataclass(frozen=True)
class HistoryContribution:
    owner: str
    exports: tuple[TableExport, ...] = ()
    classifications: tuple[TableClassification, ...] = ()

    def __post_init__(self):
        require(isinstance(self.owner, str) and OWNER.fullmatch(self.owner),
                "A contribution requires a lowercase owner name")
        for name in ("exports", "classifications"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        require(all(isinstance(item, TableExport) for item in self.exports),
                "Exports are TableExport values made by trusted assembly code")
        require(all(isinstance(item, TableClassification) for item in self.classifications),
                "Classifications are TableClassification values")
        tables = [item.table for item in self._items]
        require(tables, f"Contribution {self.owner} names no table")
        require(len({*tables}) == len(tables), f"Contribution {self.owner} defines a table more than once")

    @property
    def _items(self):
        return *self.exports, *self.classifications
