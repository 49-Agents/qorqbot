"""Revisioned retrieval boundary shared by text and future embedding indexes."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Iterable, Protocol

from qorqut_system import private_files

from .schema import ContextError, attributes as normalize_attributes, digest, value_key


class StaleIndex(ContextError):
    pass


@dataclass(frozen=True)
class SearchRecord:
    kind: str
    id: str
    text: str
    attributes: dict
    content_digest: str

    @property
    def key(self):
        return f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class SearchHit:
    kind: str
    id: str
    revision: str
    content_digest: str
    text: str
    input_mode: str | None = None


@dataclass(frozen=True)
class IndexChanges:
    base_revision: str
    revision: str
    changed: tuple[SearchRecord, ...]
    removed: tuple[str, ...]


class SearchBackend(Protocol):
    """All data is scoped to one Context; indexes never define graph authority."""

    def revision(self) -> str | None: ...
    def rebuild(self, revision: str, records: Iterable[SearchRecord]) -> None: ...
    def apply(self, changes: IndexChanges) -> None: ...
    def search(self, revision: str, query: str = "", *, kind: str | None = None,
               attributes: dict | None = None, limit: int = 20) -> list[SearchHit]: ...


def project(snapshot) -> tuple[SearchRecord, ...]:
    records = []

    def add(kind, key, text, **metadata):
        records.append(SearchRecord(kind, key, text, metadata.get("attributes", {}),
                                    digest({"text": text, **metadata})))

    for kind, items in (("node", snapshot.nodes), ("edge", snapshot.edges)):
        for item in items.values():
            attrs = item["attributes"]
            values = (str(v) for group in attrs.values() for v in group)
            add(kind, item["id"], item["summary"] + "\n" + " ".join(values), attributes=attrs)
    for note in snapshot.notes.values():
        add("note", note["id"], note["text"], objects=note["objects"])
    for key, event in snapshot.sources.items():
        if event["operation"] != "remove":
            source = event["source"]
            body = snapshot.files[source["path"]].decode(errors="replace")
            add("source", key, source["title"] + "\n" + body)
    return tuple(sorted(records, key=lambda r: r.key))


def changes_between(before, after) -> IndexChanges:
    old = {r.key: r.content_digest for r in project(before)}
    new = {r.key: r for r in project(after)}
    changed = tuple(r for k, r in new.items() if old.get(k) != r.content_digest)
    return IndexChanges(before.revision, after.revision, changed, tuple(sorted(old.keys() - new)))


@contextmanager
def _connection(path):
    # Close before replacing the index on Windows.
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def _revision(db):
    row = db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()
    return row[0] if row else None


def _tokens(query):
    return list(dict.fromkeys(re.findall(r"\w+", query)))


class SQLiteIndex:
    def __init__(self, path: Path):
        self.path = Path(path)

    def revision(self):
        if not self.path.exists():
            return None
        try:
            with _connection(self.path) as db:
                return _revision(db)
        except sqlite3.DatabaseError:
            return None

    @staticmethod
    def _schema(db):
        db.execute("CREATE TABLE state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL)")
        db.execute("CREATE TABLE records (key TEXT PRIMARY KEY, kind TEXT NOT NULL, id TEXT NOT NULL, text TEXT NOT NULL, attributes TEXT NOT NULL, content_digest TEXT NOT NULL)")
        db.execute("CREATE VIRTUAL TABLE words USING fts5(key UNINDEXED, text, tokenize='unicode61')")

    @staticmethod
    def _insert(db, record):
        db.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?)",
                   (record.key, record.kind, record.id, record.text,
                    json.dumps(record.attributes, ensure_ascii=False), record.content_digest))
        db.execute("INSERT INTO words VALUES (?, ?)", (record.key, record.text))

    def rebuild(self, revision, records):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = private_files.make_temporary_file(self.path.parent, prefix="search-", suffix=".sqlite3")
        os.close(fd)
        try:
            with _connection(temporary) as db:
                self._schema(db)
                for record in records:
                    self._insert(db, record)
                db.execute("INSERT INTO state VALUES (1, ?)", (revision,))
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def apply(self, changes):
        with _connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if (base := _revision(db)) is None or base != changes.base_revision:
                raise StaleIndex("Index delta does not match its base revision")
            keys = [(key,) for key in changes.removed] + [(r.key,) for r in changes.changed]
            db.executemany("DELETE FROM words WHERE key=?", keys)
            db.executemany("DELETE FROM records WHERE key=?", keys)
            for record in changes.changed:
                self._insert(db, record)
            db.execute("UPDATE state SET revision=? WHERE singleton=1", (changes.revision,))

    def search(self, revision, query="", *, kind=None, attributes=None, limit=20):
        return self.matched(revision, query, kind=kind, attributes=attributes, limit=limit)[0]

    def matched(self, revision, query="", *, kind=None, attributes=None, limit=20):
        """Return ranked hits and a limit-independent mode.

        Full prefix matches precede partial ones, each ordered by BM25 then key.
        Multiword queries with no full match report "any" instead of "all".
        Empty queries return "browse" in key order.
        """
        if not isinstance(query, str) or kind not in (None, "node", "edge", "note", "source"):
            raise ContextError("Invalid search text or record kind")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ContextError("limit must be an integer between 1 and 1000")
        filters = {k: set(map(value_key, v)) for k, v in normalize_attributes(attributes or {}).items()}
        tokens = _tokens(query)
        if not tokens and query.strip():
            return [], "all"

        hits = {}

        def collect(db, words, operator):
            sql = "SELECT r.* FROM records r"
            params = []
            if words:
                sql += " JOIN words ON r.key=words.key WHERE words MATCH ?"
                params.append(operator.join(f'"{w}"*' for w in words))
            if kind:
                sql += " AND r.kind=?" if words else " WHERE r.kind=?"
                params.append(kind)
            sql += " ORDER BY bm25(words), r.key" if words else " ORDER BY r.key"
            for key, record_kind, ident, text, raw, content_hash in db.execute(sql, params):
                if key in hits:
                    continue
                attrs = json.loads(raw)
                if filters and any(not values.issubset(map(value_key, attrs.get(k, [])))
                                   for k, values in filters.items()):
                    continue
                hits[key] = SearchHit(record_kind, ident, revision, content_hash, text)
                if len(hits) == limit:
                    break

        with _connection(self.path) as db:
            db.execute("BEGIN")
            if (current := _revision(db)) is None or current != revision:
                raise StaleIndex("Search index does not represent the requested revision")
            collect(db, tokens, " AND ")
            mode = "all" if tokens else "browse"
            if len(tokens) > 1 and len(hits) < limit:
                if not hits:
                    mode = "any"
                # Avoid noisy short prefixes in partial results when longer words exist.
                collect(db, [w for w in tokens if len(w) >= 3] or tokens, " OR ")
            return list(hits.values()), mode

    def absent(self, revision, query):
        """The words of the query that begin no word of any record, whatever its kind or attributes."""
        with _connection(self.path) as db:
            if _revision(db) != revision:
                raise StaleIndex("Search index does not represent the requested revision")
            held = "SELECT 1 FROM words WHERE words MATCH ? LIMIT 1"
            return [word for word in _tokens(query) if db.execute(held, (f'"{word}"*',)).fetchone() is None]
