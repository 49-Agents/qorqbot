from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any

MAX_PAGE_LIMIT = 200

__all__ = [
    "MAX_PAGE_LIMIT", "ProjectEvent", "DocumentVersion", "DocumentVersionInfo", "EventConflict", "EventPage",
    "HistoryError", "HistoryStore", "ImportConflict", "NotFound", "TransactionRequired", "VersionConflict",
    "VersionPage", "initialize_schema",
]


def _immutable(table):
    return [f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()}
    BEFORE {action} ON {table}
    BEGIN
        SELECT RAISE(ABORT, '{table} rows are immutable');
    END""" for action in ("UPDATE", "DELETE")]


# SQLite keeps this text, inner whitespace included, in databases that installations already hold.
_SCHEMA = tuple(f"\n    {statement}\n    " for statement in (
    """CREATE TABLE IF NOT EXISTS qdv_document_versions (
        namespace TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        content TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        author_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        reason TEXT NOT NULL,
        restored_from_version INTEGER,
        PRIMARY KEY (namespace, document_id, version)
    )""",
    *_immutable("qdv_document_versions"),
    """CREATE TABLE IF NOT EXISTS qdv_project_events (
        sequence INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        summary TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        data_json TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS qdv_project_events_identity
    ON qdv_project_events (project_id, event_id)""",
    """CREATE INDEX IF NOT EXISTS qdv_project_events_project_sequence
    ON qdv_project_events (project_id, sequence)""",
    *_immutable("qdv_project_events"),
))


class HistoryError(Exception):
    pass


class TransactionRequired(HistoryError):
    pass


class NotFound(HistoryError, LookupError):
    pass


class VersionConflict(HistoryError):
    def __init__(self, namespace: str, document_id: str, expected_version: int, current_version: int):
        self.namespace, self.document_id = namespace, document_id
        self.expected_version, self.current_version = expected_version, current_version
        super().__init__(f"document {document_id!r} in namespace {namespace!r} is at version "
                         f"{current_version}, not expected version {expected_version}")


class ImportConflict(HistoryError):
    """An imported version leaves a gap (existing is None) or differs from the stored one."""

    def __init__(self, namespace: str, document_id: str, version: int, current_version: int,
                 existing: DocumentVersion | None):
        self.namespace, self.document_id, self.version = namespace, document_id, version
        self.current_version, self.existing = current_version, existing
        problem = (f"is not the next version after {current_version}" if existing is None
                   else "differs from the stored version")
        super().__init__(f"imported version {version} of document {document_id!r} "
                         f"in namespace {namespace!r} {problem}")


class EventConflict(HistoryError):
    def __init__(self, project_id: str, event_id: str, existing: ProjectEvent):
        self.project_id, self.event_id, self.existing = project_id, event_id, existing
        super().__init__(f"event {event_id!r} in project {project_id!r} already exists with different contents")


@dataclass(frozen=True)
class DocumentVersionInfo:
    namespace: str
    document_id: str
    version: int
    content_sha256: str
    author_id: str
    created_at: str
    reason: str
    restored_from_version: int | None


@dataclass(frozen=True)
class DocumentVersion:
    namespace: str
    document_id: str
    version: int
    content: str
    content_sha256: str
    author_id: str
    created_at: str
    reason: str
    restored_from_version: int | None


@dataclass(frozen=True)
class VersionPage:
    """Newest first; next_before_version is None on the last page."""

    versions: tuple[DocumentVersionInfo, ...]
    next_before_version: int | None


@dataclass(frozen=True)
class ProjectEvent:
    sequence: int
    project_id: str
    event_id: str
    kind: str
    actor_id: str
    summary: str
    subject_type: str
    subject_id: str
    data: dict[str, Any]
    occurred_at: str
    recorded_at: str


@dataclass(frozen=True)
class EventPage:
    """Newest appended first; next_before_sequence is None on the last page."""

    events: tuple[ProjectEvent, ...]
    next_before_sequence: int | None


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Idempotent; runs inside the caller's transaction."""
    _require_transaction(connection)
    with closing(connection.cursor()) as cursor:
        for statement in _SCHEMA:
            cursor.execute(statement)


class HistoryStore:
    """Writes need a transaction that the caller begins and commits."""

    def __init__(self, connection: sqlite3.Connection):
        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be a sqlite3.Connection")
        self._connection = connection

    def save_document(
        self,
        namespace: str,
        document_id: str,
        content: str,
        author_id: str,
        *,
        expected_version: int,
        reason: str = "",
    ) -> DocumentVersion:
        _require_transaction(self._connection)
        _require_names(namespace=namespace, document_id=document_id)
        _require_text("content", content)
        _require_names(author_id=author_id)
        _require_int("expected_version", expected_version, 0)
        _require_text("reason", reason)
        version = self._next_version(namespace, document_id, expected_version)
        return self._append_version(namespace, document_id, version, content, author_id, reason)

    def restore_document(
        self,
        namespace: str,
        document_id: str,
        source_version: int,
        author_id: str,
        *,
        expected_version: int,
        reason: str = "",
    ) -> DocumentVersion:
        _require_transaction(self._connection)
        _require_names(namespace=namespace, document_id=document_id)
        _require_int("source_version", source_version, 1)
        _require_names(author_id=author_id)
        _require_int("expected_version", expected_version, 0)
        _require_text("reason", reason)
        version = self._next_version(namespace, document_id, expected_version)
        content = self.get_document(namespace, document_id, version=source_version).content
        return self._append_version(namespace, document_id, version, content, author_id, reason, source_version)

    def import_document_version(
        self,
        namespace: str,
        document_id: str,
        version: int,
        content: str,
        author_id: str,
        *,
        created_at: str,
        reason: str = "",
        restored_from_version: int | None = None,
    ) -> DocumentVersion:
        """Keeps the original author and time; an identical stored version is returned unchanged."""
        _require_transaction(self._connection)
        _require_names(namespace=namespace, document_id=document_id)
        _require_int("version", version, 1)
        _require_text("content", content)
        _require_names(author_id=author_id)
        created = _normalize_timestamp(created_at, "created_at")
        _require_text("reason", reason)
        if restored_from_version is not None:
            _require_int("restored_from_version", restored_from_version, 1)
            if restored_from_version >= version:
                raise ValueError("restored_from_version must be an earlier version")
        current = self._current_version(namespace, document_id)
        if version <= current:
            existing = self.get_document(namespace, document_id, version=version)
            given = dict(content=content, author_id=author_id, created_at=created, reason=reason,
                         restored_from_version=restored_from_version)
            if any(getattr(existing, name) != value for name, value in given.items()):
                raise ImportConflict(namespace, document_id, version, current, existing)
            return existing
        if version != current + 1:
            raise ImportConflict(namespace, document_id, version, current, None)
        return self._append_version(namespace, document_id, version, content, author_id, reason,
                                    restored_from_version, created)

    def get_document(self, namespace: str, document_id: str, *, version: int | None = None) -> DocumentVersion:
        _require_names(namespace=namespace, document_id=document_id)
        where, params = "namespace = ? AND document_id = ?", (namespace, document_id)
        if version is None:
            where, target = f"{where} ORDER BY version DESC LIMIT 1", "document"
        else:
            _require_int("version", version, 1)
            where, params = f"{where} AND version = ?", (*params, version)
            target = f"version {version} of document"
        found, _ = self._select(DocumentVersion, where, params)
        if not found:
            raise NotFound(f"{target} {document_id!r} in namespace {namespace!r} not found")
        return found[0]

    def list_versions(
        self,
        namespace: str,
        document_id: str,
        *,
        before_version: int | None = None,
        limit: int = 50,
    ) -> VersionPage:
        """before_version is exclusive."""
        _require_names(namespace=namespace, document_id=document_id)
        return VersionPage(*self._page(DocumentVersionInfo, "namespace = ? AND document_id = ?",
                                       (namespace, document_id), "version", before_version, limit))

    def diff_document(self, namespace: str, document_id: str, from_version: int, to_version: int) -> str:
        """Unified diff; empty when the contents are equal."""
        _require_int("from_version", from_version, 1)
        _require_int("to_version", to_version, 1)
        # Lines end only at "\n", so that other Unicode line separators stay inside their line.
        old, new = [
            re.findall(".*\n|.+", self.get_document(namespace, document_id, version=number).content)
            for number in (from_version, to_version)
        ]
        label = f"{namespace} {document_id} version "
        lines = difflib.unified_diff(old, new, f"{label}{from_version}", f"{label}{to_version}")
        return "".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines)

    def append_event(
        self,
        project_id: str,
        event_id: str,
        kind: str,
        actor_id: str,
        summary: str,
        *,
        subject_type: str,
        subject_id: str,
        occurred_at: str,
        data: dict[str, Any] | None = None,
    ) -> ProjectEvent:
        """An identical event already stored under this identity is returned unchanged."""
        _require_transaction(self._connection)
        _require_names(project_id=project_id, event_id=event_id, kind=kind, actor_id=actor_id)
        _require_text("summary", summary)
        _require_names(subject_type=subject_type, subject_id=subject_id)
        given = dict(kind=kind, actor_id=actor_id, summary=summary, subject_type=subject_type,
                     subject_id=subject_id, occurred_at=_normalize_timestamp(occurred_at, "occurred_at"))
        data_json = _canonical_json(data)
        try:
            existing = self.get_event(project_id, event_id)
        except NotFound:
            pass
        else:
            if (any(getattr(existing, name) != value for name, value in given.items())
                    or _canonical_json(existing.data) != data_json):
                raise EventConflict(project_id, event_id, existing)
            return existing
        row = dict(given, project_id=project_id, event_id=event_id, data_json=data_json, recorded_at=_utc_now())
        sequence = self._insert("qdv_project_events", row)
        return ProjectEvent(sequence=sequence, data=json.loads(row.pop("data_json")), **row)

    def get_event(self, project_id: str, event_id: str) -> ProjectEvent:
        _require_names(project_id=project_id, event_id=event_id)
        found, _ = self._select(ProjectEvent, "project_id = ? AND event_id = ?", (project_id, event_id))
        if not found:
            raise NotFound(f"event {event_id!r} in project {project_id!r} not found")
        return found[0]

    def list_events(self, project_id: str, *, before_sequence: int | None = None, limit: int = 50) -> EventPage:
        """before_sequence is exclusive."""
        _require_names(project_id=project_id)
        return EventPage(*self._page(ProjectEvent, "project_id = ?", (project_id,), "sequence",
                                     before_sequence, limit))

    def _execute(self, sql, params):
        with closing(self._connection.cursor()) as cursor:
            cursor.row_factory = None  # (rows, lastrowid), rows plain tuples whatever the caller set on the connection
            return cursor.execute(sql, params).fetchall(), cursor.lastrowid

    def _insert(self, table, row):
        marks = ", ".join("?" * len(row))
        return self._execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))[1]

    def _select(self, cls, where, params, limit=1):
        """At most limit records of cls, and whether the query found more."""
        event = cls is ProjectEvent
        columns = ", ".join("data_json" if field.name == "data" else field.name for field in fields(cls))
        table = "qdv_project_events" if event else "qdv_document_versions"
        rows = self._execute(f"SELECT {columns} FROM {table} WHERE {where}", params)[0]
        records = tuple(cls(*row[:8], json.loads(row[8]), *row[9:]) if event else cls(*row) for row in rows[:limit])
        return records, len(rows) > limit

    def _page(self, cls, where, params, key, before, limit):
        _require_int("limit", limit)
        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE_LIMIT}")
        if before is not None:
            _require_int(f"before_{key}", before, 1)
            where, params = f"{where} AND {key} < ?", (*params, before)
        records, more = self._select(cls, f"{where} ORDER BY {key} DESC LIMIT ?", (*params, limit + 1), limit)
        return records, getattr(records[-1], key) if more else None

    def _current_version(self, namespace, document_id):
        return self._execute(
            "SELECT COALESCE(MAX(version), 0) FROM qdv_document_versions WHERE namespace = ? AND document_id = ?",
            (namespace, document_id),
        )[0][0][0]

    def _next_version(self, namespace, document_id, expected_version):
        current = self._current_version(namespace, document_id)
        if expected_version != current:
            raise VersionConflict(namespace, document_id, expected_version, current)
        return current + 1

    def _append_version(self, namespace, document_id, version, content, author_id, reason,
                        restored_from_version=None, created_at=None):
        record = DocumentVersion(
            namespace, document_id, version, content, hashlib.sha256(content.encode("utf-8")).hexdigest(),
            author_id, created_at or _utc_now(), reason, restored_from_version,
        )
        self._insert("qdv_document_versions", vars(record))
        return record


def _require_transaction(connection):
    if not connection.in_transaction:
        raise TransactionRequired(
            "an active caller-owned transaction is required; run BEGIN (BEGIN IMMEDIATE for writers) first"
        )


def _require_text(field, value):
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    value.encode("utf-8")  # rejects lone surrogates


def _require_names(**values):
    for field, value in values.items():
        _require_text(field, value)
        if not value.strip():
            raise ValueError(f"{field} must be a nonblank string")


def _require_int(field, value, minimum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be at least {minimum}")


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _normalize_timestamp(value, field):
    if not isinstance(value, str):
        raise TypeError(f"{field} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} is not an ISO-8601 timestamp: {value!r}") from None
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _canonical_json(data):
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise TypeError("data must be a JSON object (dict) or None")
    _check_json_value(data, "data")
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    text.encode("utf-8")
    return text


def _check_json_value(value, path):
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_json_value(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} has a non-string object key {key!r}")
            _check_json_value(item, f"{path}.{key}")
    elif not (value is None or isinstance(value, (int, str))):
        raise TypeError(f"{path} contains a non-JSON value of type {type(value).__name__}")
