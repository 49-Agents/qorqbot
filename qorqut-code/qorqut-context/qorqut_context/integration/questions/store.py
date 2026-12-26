from __future__ import annotations

from contextlib import closing, contextmanager
from functools import cache, partial
import hashlib
import json
import os
import sqlite3
import uuid

from qorqut_context.schema import ensure, refuse
from qorqut_system import private_files

KINDS = ("event", "node", "edge", "note")
ACTIONS = ("create", "update", "delete")
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
SCHEMA_VERSION = 1
BUSY_TIMEOUT = 30  # seconds

# Stored schema text: every character, line breaks included, is fixed.
SCHEMA = (
    """CREATE TABLE questions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        text TEXT NOT NULL CHECK (length(text) > 0),
        origin_event_id TEXT
    )""",
    """CREATE TABLE question_related (
        question_seq INTEGER NOT NULL REFERENCES questions(seq) ON DELETE CASCADE,
        position INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('event', 'node', 'edge', 'note')),
        ref_id TEXT NOT NULL CHECK (length(ref_id) > 0),
        PRIMARY KEY (question_seq, position),
        UNIQUE (question_seq, kind, ref_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX question_related_ref ON question_related (kind, ref_id)",
    """CREATE TABLE deliveries (
        event_id TEXT PRIMARY KEY,
        published_commit TEXT NOT NULL,
        question_count INTEGER NOT NULL CHECK (question_count >= 0)
    ) WITHOUT ROWID""",
    """CREATE TABLE mutations (
        request_key TEXT PRIMARY KEY,
        digest TEXT NOT NULL CHECK (length(digest) = 64),
        action TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete')),
        question_id TEXT NOT NULL CHECK (length(question_id) > 0),
        applied INTEGER NOT NULL CHECK (applied IN (0, 1))
    ) WITHOUT ROWID""",
)


class QuestionError(Exception):
    pass


class QuestionNotFound(QuestionError):
    pass


class QuestionConflict(QuestionError):
    """A request key or a delivery was used before for something else."""


class QuestionStoreError(Exception):
    """The file cannot be used as a question store."""


_check = partial(ensure, error=QuestionError)


def _text(value, name="text"):
    _check(isinstance(value, str) and value.strip(), f"{name} must be a non-empty string")
    with refuse(UnicodeEncodeError, f"{name} must be valid Unicode text", QuestionError):
        value.encode()
    return value


def _identifier(value, name):
    _check(isinstance(value, str) and value and value == value.strip(),
           f"{name} must be a non-empty string without surrounding whitespace")
    return _text(value, name)


def _kind(value, name):
    _check(value in KINDS, f"{name} must be one of: {', '.join(KINDS)}")
    return value


def _related(values):
    _check(values is None or isinstance(values, (list, tuple)), "related must be a list of {kind, id} objects")
    links = {}
    for index, link in enumerate(values or ()):
        name = f"related[{index}]"
        _check(isinstance(link, dict) and set(link) == {"kind", "id"}, f"{name} must be an object with exactly kind and id")
        key = _kind(link["kind"], f"{name}.kind"), _identifier(link["id"], f"{name}.id")
        links[key] = dict(zip(("kind", "id"), key))
    return list(links.values())


def _batch(questions):
    _check(isinstance(questions, (list, tuple)), "questions must be a list")
    batch = []
    for index, entry in enumerate(questions):
        name = f"questions[{index}]"
        _check(isinstance(entry, dict) and {"text"} <= set(entry) <= {"text", "related"},
               f"{name} must be an object with text and optional related")
        batch.append((_text(entry["text"], f"{name}.text"), _related(entry.get("related"))))
    return batch


def _integer(value, name, low, high=None):
    _check(isinstance(value, int) and not isinstance(value, bool) and low <= value and (high is None or value <= high),
           f"{name} must be an integer " + (f"at least {low}" if high is None else f"between {low} and {high}"))


def normalize_mutation(action, question_id=None, text=None, related=None):
    _check(action in ACTIONS, f"action must be one of: {', '.join(ACTIONS)}")
    creates, changes = action == "create", text is not None or related is not None
    if creates:
        _check(question_id is None, "create does not take a question_id")
    else:
        _identifier(question_id, "question_id")
        _check(action == "update" or not changes, "delete takes only a question_id")
        _check(action == "delete" or changes, "update needs text, related or both")
    return {"action": action, "question_id": question_id,
            "text": _text(text) if creates or text is not None else None,
            "related": _related(related) if creates or related is not None else None}


def mutation_digest(change):
    return hashlib.sha256(json.dumps(change, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _structure(connection):
    return {(*names, " ".join((sql or "").split())) for *names, sql in connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type IN ('table', 'index')")}


@cache
def _expected_structure():
    with closing(sqlite3.connect(":memory:")) as connection:
        for statement in SCHEMA:
            connection.execute(statement)
        return _structure(connection)


def _questions(connection, clause, *parameters):
    """The questions, as ``q``, that a WHERE, ORDER or LIMIT clause selects."""
    return [{"id": question_id, "text": text,
             "related": [{"kind": kind, "id": ref_id} for kind, ref_id in connection.execute(
                 "SELECT kind, ref_id FROM question_related WHERE question_seq = ? ORDER BY position", (seq,))],
             "origin_event_id": origin}
            for seq, question_id, text, origin in connection.execute(
                f"SELECT q.seq, q.id, q.text, q.origin_event_id FROM questions q {clause}", parameters).fetchall()]


def _question(connection, question_id):
    return next(iter(_questions(connection, "WHERE q.id = ?", question_id)), None)


def _link(connection, question_id, related):
    seq = connection.execute("SELECT seq FROM questions WHERE id = ?", (question_id,)).fetchone()[0]
    connection.execute("DELETE FROM question_related WHERE question_seq = ?", (seq,))
    connection.executemany("INSERT INTO question_related (question_seq, position, kind, ref_id) VALUES (?, ?, ?, ?)",
                           [(seq, position, link["kind"], link["id"]) for position, link in enumerate(related)])


def _insert(connection, text, related, origin_event_id=None):
    question_id = str(uuid.uuid4())
    connection.execute("INSERT INTO questions (id, text, origin_event_id) VALUES (?, ?, ?)",
                       (question_id, text, origin_event_id))
    _link(connection, question_id, related)
    return question_id


def _update(connection, question_id, text, related):
    ensure(_question(connection, question_id), f"question not found: {question_id}", QuestionNotFound)
    if text is not None:
        connection.execute("UPDATE questions SET text = ? WHERE id = ?", (text, question_id))
    if related is not None:
        _link(connection, question_id, related)


def _delete(connection, question_id):
    return connection.execute("DELETE FROM questions WHERE id = ?", (question_id,)).rowcount > 0


def _was_delivered(connection, event_id, published_commit):
    row = connection.execute("SELECT published_commit FROM deliveries WHERE event_id = ?", (event_id,)).fetchone()
    if row:
        ensure(row[0] == published_commit, f"event {event_id} was already delivered for commit {row[0]}", QuestionConflict)
    return row is not None


class QuestionStore:
    """Only a write or ``initialize`` creates the file; a read of a store that was never written finds nothing."""

    def __init__(self, path):
        with refuse(TypeError, "a database path is required", QuestionError):
            path = os.fsdecode(path)
        _check(path and path != ":memory:", "a database file path is required")
        self.path = os.path.abspath(path)

    def exists(self):
        return os.path.exists(self.path)

    def initialize(self):
        with self._session(True):
            return True

    def _unopened(self, error):
        return QuestionStoreError(f"cannot open question database {self.path}: {error}")

    def _prepare(self, connection, create):
        """Whether the store holds its tables, which ``create`` adds to an empty file."""
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                ensure(not connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone(),
                       f"{self.path} is a database but not a question store", QuestionStoreError)
                if create:
                    for statement in (*SCHEMA, f"PRAGMA user_version = {SCHEMA_VERSION}"):
                        connection.execute(statement)
                return create
            ensure(version == SCHEMA_VERSION, f"{self.path} has unsupported question store version {version}",
                   QuestionStoreError)
            ensure(_structure(connection) == _expected_structure(),
                   f"{self.path} is a database but not a question store: its tables and indexes do not match the "
                   "question store schema", QuestionStoreError)
            return True
        except sqlite3.DatabaseError as error:
            if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
                raise
            raise self._unopened(error) from error

    @contextmanager
    def _session(self, write):
        """One transaction; a read gets ``None`` while the store was never written."""
        if write:
            try:
                private_files.ensure_entry(*os.path.split(self.path))
            except OSError as error:
                raise self._unopened(error) from error
        elif not self.exists():
            yield None
            return
        with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT, isolation_level=None)) as connection, connection:
            for setting in ("foreign_keys = ON", "secure_delete = ON", "synchronous = FULL"):
                connection.execute(f"PRAGMA {setting}")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection if self._prepare(connection, write) else None

    def create(self, text, related=None, origin_event_id=None):
        text, related = _text(text), _related(related)
        if origin_event_id is not None:
            _identifier(origin_event_id, "origin_event_id")
        with self._session(True) as connection:
            return _question(connection, _insert(connection, text, related, origin_event_id))

    def read(self, question_id):
        _identifier(question_id, "question id")
        with self._session(False) as connection:
            return connection and _question(connection, question_id)

    def update(self, question_id, *, text=None, related=None):
        change = normalize_mutation("update", question_id, text, related)
        with self._session(True) as connection:
            _update(connection, question_id, change["text"], change["related"])
            return _question(connection, question_id)

    def delete(self, question_id):
        _identifier(question_id, "question id")
        with self._session(True) as connection:
            return _delete(connection, question_id)

    def list(self, *, related_kind=None, related_id=None, offset=0, limit=DEFAULT_LIMIT):
        _check((related_kind is None) == (related_id is None), "related_kind and related_id must be given together")
        _integer(offset, "offset", 0)
        _integer(limit, "limit", 1, MAX_LIMIT)
        where, linked = "", ()
        if related_kind is not None:
            linked = _kind(related_kind, "related_kind"), _identifier(related_id, "related_id")
            where = ("WHERE EXISTS (SELECT 1 FROM question_related r "
                     "WHERE r.question_seq = q.seq AND r.kind = ? AND r.ref_id = ?)")
        with self._session(False) as connection:
            items = connection and _questions(connection, f"{where} ORDER BY q.seq LIMIT ? OFFSET ?", *linked, limit + 1, offset)
        return {"items": (items or [])[:limit], "next_offset": offset + limit if items and len(items) > limit else None}

    def mutate(self, request_key, action, *, question_id=None, text=None, related=None):
        """Changes a question once per request key; a repeat of the key answers from its receipt."""
        _identifier(request_key, "request_key")
        change = normalize_mutation(action, question_id, text, related)
        digest = mutation_digest(change)
        with self._session(True) as connection:
            receipt = connection.execute("SELECT digest, question_id, applied FROM mutations WHERE request_key = ?",
                                         (request_key,)).fetchone()
            if receipt:
                ensure(receipt[0] == digest, "this request key was already used for a different question change",
                       QuestionConflict)
                _, question_id, applied = receipt
            else:
                applied = True
                if action == "create":
                    question_id = _insert(connection, change["text"], change["related"])
                elif action == "update":
                    _update(connection, question_id, change["text"], change["related"])
                else:
                    applied = _delete(connection, question_id)
                connection.execute(
                    "INSERT INTO mutations (request_key, digest, action, question_id, applied) VALUES (?, ?, ?, ?, ?)",
                    (request_key, digest, action, question_id, int(applied)))
            current = None if action == "delete" else _question(connection, question_id)
            return {"action": action, "question_id": question_id, "applied": bool(applied), "replayed": receipt is not None,
                    "related": current["related"] if current else []}

    def deliver(self, event_id, published_commit, questions):
        """Adds the questions of an event once, also when they were deleted since."""
        _identifier(event_id, "event_id")
        _identifier(published_commit, "published_commit")
        batch = _batch(questions)
        with self._session(True) as connection:
            repeated = _was_delivered(connection, event_id, published_commit)
            if not repeated:
                for text, related in batch:
                    _insert(connection, text, related, event_id)
                connection.execute("INSERT INTO deliveries (event_id, published_commit, question_count) VALUES (?, ?, ?)",
                                   (event_id, published_commit, len(batch)))
        return {"inserted": 0 if repeated else len(batch), "already_delivered": repeated}

    def delivered(self, event_id, published_commit):
        _identifier(event_id, "event_id")
        _identifier(published_commit, "published_commit")
        with self._session(False) as connection:
            return connection is not None and _was_delivered(connection, event_id, published_commit)
