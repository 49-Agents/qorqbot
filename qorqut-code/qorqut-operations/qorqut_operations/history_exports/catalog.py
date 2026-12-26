from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import marshal
import sqlite3
from types import MappingProxyType
from typing import Any

from qorqut_operations.contracts import canonical_bytes, freeze
from qorqut_operations.errors import DomainError

from .contributions import (EXPORTED, REPRESENTED, HistoryContribution, RowRequest, TableClassification, TableExport,
                            quoted)
from .fields import FieldValueError, HistoryCompositionError, require

FORMAT = "qorqut-operations-history-export"
VERSION = 1
FINGERPRINT_ROWS = 2000


class HistoryExportError(DomainError):
    """Names the table, the field and the Python type at most, never a stored value."""

    def __init__(self, code, message, *, table=None, field=None):
        named = {"table": table, "field": field}
        super().__init__(code, message, details={key: name for key, name in named.items() if name is not None} or None)
        self.table, self.field = table, field


@dataclass(frozen=True)
class SchemaIdentity:
    name: str
    version: int
    digest: str


def shard_id(key: tuple[Any, ...], hex_digits: int) -> str | None:
    return hashlib.sha256(canonical_bytes(key)).hexdigest()[:hex_digits] if hex_digits else None


@dataclass(frozen=True)
class ExportedTable:
    """``rows`` are sorted by ``key``, null first."""

    table: str
    owner: str
    columns: tuple[str, ...]
    key: tuple[str, ...]
    shard_hex: int
    rows: tuple[Mapping[str, Any], ...]
    fingerprint: str | None = None

    def shard_of(self, row: Mapping[str, Any]) -> str | None:
        return shard_id(tuple(row[name] for name in self.key), self.shard_hex)

    def files(self) -> dict[str, bytes]:
        """The table as JSON lines, by path in the history tree."""
        lines = {}
        for row in self.rows:
            shard = self.shard_of(row)
            name = self.table if shard is None else f"{self.table}/{shard}"
            lines.setdefault(f"database/{name}.jsonl", []).append(canonical_bytes(row) + b"\n")
        return {path: b"".join(content) for path, content in lines.items()}


@dataclass(frozen=True)
class UnchangedTable:
    """The caller already holds this table's ``rows`` (a count here) from the export with the same fingerprint."""

    table: str
    owner: str
    rows: int
    fingerprint: str


@dataclass(frozen=True)
class HistoryExport:
    format: str
    version: int
    schema: SchemaIdentity
    tables: Mapping[str, ExportedTable]
    manifest: Mapping[str, Any]
    missing: tuple[str, ...]
    coverage_complete: bool
    unchanged: Mapping[str, UnchangedTable]

    def counts(self) -> dict[str, int]:
        return {name: table["rows"] for name, table in self.manifest["tables"].items()}

    def manifest_bytes(self) -> bytes:
        return canonical_bytes(self.manifest)


def _fingerprint(source: list) -> str | None:
    """Of the rows as they were read; ``None`` when a value cannot be encoded, which never counts as unchanged."""
    digest = hashlib.sha256(b"rows:%d\n" % len(source))
    try:
        for start in range(0, len(source), FINGERPRINT_ROWS):
            # Version 2 has no references between equal objects: the bytes depend on types and content alone.
            digest.update(marshal.dumps(source[start:start + FINGERPRINT_ROWS], 2))
    except ValueError:
        return None
    return digest.hexdigest()


def _schema_of(uow):
    if getattr(uow, "writable", None) is not False or not hasattr(uow, "connection"):
        raise HistoryExportError("history_export_read_only", "History export requires an existing read-only unit")
    try:
        target = uow.database.assembly.target
        return SchemaIdentity(str(target.name), int(target.version), str(target.digest))
    except AttributeError:
        raise HistoryExportError("history_export_read_only",
                                 "History export requires an Operations unit with a composed schema identity") from None


def _selected(uow, export):
    request = RowRequest(export.table, export.source_columns)
    try:
        if export.selector is None:
            return request.select(uow)
        return [dict(row) if isinstance(row, Mapping) else row for row in export.selector(uow, request)]
    except HistoryExportError:
        raise
    except Exception as error:
        problem = ("Reading the table failed inside the read-only unit" if isinstance(error, sqlite3.Error)
                   else f"Reading the rows failed ({type(error).__name__})")
        raise HistoryExportError("history_export_failed", problem, table=export.table) from error


@dataclass(frozen=True)
class ExportCatalog:
    """``exports`` and ``classifications`` map a table to its owner and declaration."""

    contributions: tuple[HistoryContribution, ...]
    exports: Mapping[str, tuple[str, TableExport]] = field(init=False, repr=False, compare=False)
    classifications: Mapping[str, tuple[str, TableClassification]] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        contributions = tuple(self.contributions)
        owners, declared = set(), {}
        for contribution in contributions:
            require(isinstance(contribution, HistoryContribution),
                    "A catalog holds HistoryContribution values made by trusted assembly code")
            owner = contribution.owner
            require(owner not in owners, f"Contribution owner defined twice: {owner}")
            owners.add(owner)
            for item in contribution._items:
                require(item.table not in declared, f"Table defined by more than one contribution: {item.table}")
                declared[item.table] = owner, item
        exports, classifications = (
            MappingProxyType({table: declared[table] for table in sorted(declared) if isinstance(declared[table][1], kind)})
            for kind in (TableExport, TableClassification))
        for table, (_, item) in declared.items():
            if table in classifications and item.kind == REPRESENTED:
                require(item.canonical in exports,
                        f"Table {table} is represented by {item.canonical}, which is not an exported table")
        for name, value in (("contributions", tuple(sorted(contributions, key=lambda item: item.owner))),
                            ("exports", exports), ("classifications", classifications)):
            object.__setattr__(self, name, value)

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(sorted((*self.exports, *self.classifications)))

    def export(self, uow: Any, held: Mapping[str, str] | None = None) -> HistoryExport:
        """``held`` maps a table to its fingerprint in an earlier export by this catalog that the caller still has: with
        the same rows now, the table is only counted, under ``unchanged``."""
        schema = _schema_of(uow)
        actual = [row[0] for row in uow.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]
        unknown = [name for name in self.tables if name not in actual]
        require(not unknown, "Classified tables do not exist in the schema: " + ", ".join(unknown[:8]))
        omitted = {}
        for table, (_, export) in self.exports.items():
            columns = {row[1] for row in uow.connection.execute(f"PRAGMA table_xinfo({quoted(table)})")}
            absent = [name for name in export.source_columns if name not in columns]
            require(not absent, f"Export of {table} names columns the schema lacks: {', '.join(absent[:8])}")
            omitted[table] = sorted(columns.difference(export.source_columns))
        missing = tuple(name for name in actual if name not in self.exports and name not in self.classifications)

        tables, unchanged, exported = {}, {}, {}
        for table, (owner, export) in self.exports.items():
            source = _selected(uow, export)
            fingerprint = _fingerprint(source)
            if fingerprint is not None and fingerprint == (held or {}).get(table):
                unchanged[table] = UnchangedTable(table, owner, len(source), fingerprint)
            else:
                tables[table] = ExportedTable(table, owner, export.source_columns, export.key, export.shard_hex,
                                              self._checked(export, source), fingerprint)
            exported[table] = {
                "classification": EXPORTED, "owner": owner, "rows": len(source),
                "columns": {name: kind.describe() for name, kind in sorted(export.columns.items())},
                "structured": {name: item.schema.describe() for name, item in sorted(export.structured.items())},
                "key": export.key, "shard_hex": export.shard_hex, "selector": export.selector is not None,
                "omitted_columns": omitted[table]}
        exclusions = {
            table: {"classification": item.kind, "owner": owner, "reason": item.reason,
                    **({} if item.canonical is None else {"canonical": item.canonical})}
            for table, (owner, item) in self.classifications.items()}
        manifest = freeze({"format": FORMAT, "version": VERSION, "schema": schema, "coverage_complete": not missing,
                           "missing": missing, "tables": exported, "exclusions": exclusions})
        return HistoryExport(FORMAT, VERSION, schema, MappingProxyType(tables), manifest, missing, not missing,
                             MappingProxyType(unchanged))

    def _checked(self, export, source):
        rows = [self._row(export, row) for row in source]
        # A null key column means the global scope.
        keys = [tuple((row[name] is not None, row[name]) for name in export.key) for row in rows]
        if len({*keys}) != len(keys):
            raise HistoryExportError("history_export_invalid", "The declared stable key is not unique",
                                     table=export.table)
        return tuple(freeze(rows[index]) for index in sorted(range(len(rows)), key=keys.__getitem__))

    @staticmethod
    def _row(export: TableExport, source: Any) -> dict[str, Any]:
        def refusal(problem, column=None):
            return HistoryExportError("history_export_invalid", problem, table=export.table, field=column)

        if not isinstance(source, Mapping):
            raise refusal("A selected row is not a mapping")
        if source.keys() != (expected := {*export.columns, *export.structured}):
            extra = sorted(str(name) for name in source if name not in expected)
            raise refusal(f"Rows carry undeclared fields: {', '.join(extra[:5])}" if extra else
                          f"Rows lack declared fields: {', '.join(sorted(expected - source.keys())[:5])}")
        row = {}
        try:
            for column, kind in export.columns.items():
                row[column] = kind.check(source[column], column)
        except FieldValueError as error:
            raise refusal(f"Value rejected: {error}", column) from None
        for column, projection in export.structured.items():
            try:
                value = projection.project(source[column])
            except Exception as error:
                raise refusal(f"Projection failed ({type(error).__name__})", column) from None
            try:
                row[column] = projection.schema.check(value, column)
            except FieldValueError as error:
                raise refusal(f"Projection rejected: {error}", column) from None
        return row
