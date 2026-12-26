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

from .schema import RECORD_KINDS, ContextError, attributes as normalize_attributes, digest, ensure, value_key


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
    def revision(self) -> str | None: ...
    def rebuild(self, revision: str, records: Iterable[SearchRecord]) -> None: ...
    def apply(self, changes: IndexChanges) -> None: ...
    def search(self, revision: str, query: str = "", *, kind: str | None = None, attributes: dict | None = None,
               limit: int = 20) -> list[SearchHit]: ...


def _record(kind, key, *lines, **members):
    text = "\n".join(lines)
    return SearchRecord(kind, key, text, members.get("attributes", {}), digest({"text": text, **members}))


def project(snapshot) -> tuple[SearchRecord, ...]:
    records = [_record("note", note["id"], note["text"], objects=note["objects"]) for note in snapshot.notes.values()]
    for kind in ("node", "edge"):
        for item in getattr(snapshot, kind + "s").values():
            members = " ".join(str(value) for values in item["attributes"].values() for value in values)
            records.append(_record(kind, item["id"], item["summary"], members, attributes=item["attributes"]))
    for key, event in snapshot.sources.items():
        if event["operation"] != "remove":
            source = event["source"]
            records.append(_record("source", key, source["title"],
                                   snapshot.files[source["path"]].decode(errors="replace")))
    return tuple(sorted(records, key=lambda record: record.key))


def changes_between(before, after) -> IndexChanges:
    old = {record.key: record.content_digest for record in project(before)}
    changed = []
    for record in project(after):
        if old.pop(record.key, None) != record.content_digest:
            changed.append(record)
    return IndexChanges(before.revision, after.revision, tuple(changed), tuple(sorted(old)))


@contextmanager
def _connection(path):
    # Closed at once: Windows cannot replace an index file that is open.
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def _revision(db):
    row = db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()
    return row and row[0]


def _expect(db, revision, problem="Search index does not represent the requested revision"):
    ensure(revision is not None and _revision(db) == revision, problem, StaleIndex)


def _words(query):
    return list(dict.fromkeys(re.findall(r"\w+", query)))


def _insert(db, record):
    db.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?)",
               (record.key, record.kind, record.id, record.text, json.dumps(record.attributes, ensure_ascii=False),
                record.content_digest))
    db.execute("INSERT INTO words VALUES (?, ?)", (record.key, record.text))


class SQLiteIndex:
    def __init__(self, path: Path):
        self.path = Path(path)

    def revision(self):
        try:
            if self.path.exists():
                with _connection(self.path) as db:
                    return _revision(db)
        except sqlite3.DatabaseError:
            pass
        return None

    def rebuild(self, revision, records):
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        handle, temporary = private_files.make_temporary_file(folder, prefix="search-", suffix=".sqlite3")
        os.close(handle)
        try:
            with _connection(temporary) as db:
                db.execute("CREATE TABLE state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL)")
                db.execute("CREATE TABLE records (key TEXT PRIMARY KEY, kind TEXT NOT NULL, id TEXT NOT NULL, text TEXT NOT NULL, attributes TEXT NOT NULL, content_digest TEXT NOT NULL)")
                db.execute("CREATE VIRTUAL TABLE words USING fts5(key UNINDEXED, text, tokenize='unicode61')")
                for record in records:
                    _insert(db, record)
                db.execute("INSERT INTO state VALUES (1, ?)", (revision,))
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def apply(self, changes):
        with _connection(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            _expect(db, changes.base_revision, "Index delta does not match its base revision")
            outdated = [(key,) for key in (*changes.removed, *(record.key for record in changes.changed))]
            for table in ("words", "records"):
                db.executemany(f"DELETE FROM {table} WHERE key=?", outdated)
            for record in changes.changed:
                _insert(db, record)
            db.execute("UPDATE state SET revision=? WHERE singleton=1", (changes.revision,))

    def search(self, revision, query="", *, kind=None, attributes=None, limit=20):
        return self.matched(revision, query, kind=kind, attributes=attributes, limit=limit)[0]

    def matched(self, revision, query="", *, kind=None, attributes=None, limit=20):
        """``(hits, mode)``: records with every word before those with some, each by BM25 then key.

        The mode is ``all``, ``any`` when no record holds every word, or ``browse`` for an empty query, in key order.
        """
        ensure(isinstance(query, str) and kind in (None, *RECORD_KINDS, "source"), "Invalid search text or record kind")
        ensure(type(limit) is int and 1 <= limit <= 1000, "limit must be an integer between 1 and 1000")
        filters = {name: set(map(value_key, members))
                   for name, members in normalize_attributes(attributes or {}).items()}
        words, hits = _words(query), {}
        if not words and query.strip():
            return [], "all"

        def collect(operator, terms):
            given = {"words MATCH ?": operator.join(f'"{term}"*' for term in terms), "r.kind=?": kind}
            given = {condition: value for condition, value in given.items() if value}
            sql = "SELECT r.* FROM records r" + (" JOIN words ON r.key=words.key" if terms else "")
            sql += (" WHERE " if given else "") + " AND ".join(given)
            for key, found, ident, text, held, content_digest in db.execute(
                    f"{sql} ORDER BY {'bm25(words), ' if terms else ''}r.key", list(given.values())):
                if len(hits) == limit:
                    return
                held = json.loads(held) if filters else {}
                if key not in hits and all(members <= set(map(value_key, held.get(name, [])))
                                           for name, members in filters.items()):
                    hits[key] = SearchHit(found, ident, revision, content_digest, text)

        with _connection(self.path) as db:
            db.execute("BEGIN")
            _expect(db, revision)
            collect(" AND ", words)
            mode = "any" if len(words) > 1 and not hits else "all" if words else "browse"
            if len(words) > 1 and len(hits) < limit:
                # Short prefixes match too much to count as partial results beside longer words.
                collect(" OR ", [word for word in words if len(word) >= 3] or words)
        return list(hits.values()), mode

    def absent(self, revision, query):
        """The words of the query that begin no word of any record, whatever its kind or attributes."""
        with _connection(self.path) as db:
            _expect(db, revision)
            return [word for word in _words(query)
                    if not db.execute("SELECT 1 FROM words WHERE words MATCH ? LIMIT 1", (f'"{word}"*',)).fetchone()]
