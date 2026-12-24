"""The Trace store: one derived SQLite file of ordered events (``docs/TRACE.md`` section 1).

The file is ``operations/.runtime/trace.sqlite3`` (WAL). It is derived from what Qorqbot already keeps (the captured
transcripts and a few operations tables), so it has no store-upgrade step and no history catalog entry: delete it and it
rebuilds. It holds one-line summaries, references and source pointers, never bodies; ``read_body`` reads a body from the
captured transcript or the operations table row that the ``source`` of an event names.

Public names (the other Trace modules import these; the signatures are stable):

``SCHEMA_VERSION``
    The code's schema version, kept in ``PRAGMA user_version``.
``trace_path(instance_root) -> Path``
    ``<instance_root>/operations/.runtime/trace.sqlite3``.
``open_trace(instance_root, *, readonly=False) -> sqlite3.Connection``
    Opens the store with ``sqlite3.Row`` rows. A writer connection creates the file and its tables, and drops and rebuilds
    them when the file's ``user_version`` differs from ``SCHEMA_VERSION`` (the file is derived, so nothing is lost). A
    ``readonly`` connection never creates or changes anything: it raises ``TraceUnavailable`` when the file is missing or
    was written by another schema version.
``event_id(source, kind, sub="") -> str``
    ``sha256("{source}|{kind}|{sub}")`` hex, first 32 characters. ``sub`` tells apart several events that come from one
    source record (for example the content-block index inside one transcript record).
``norm_ts(value) -> str | None``
    Any timestamp form seen in the app to ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` (UTC): ISO 8601 with ``Z`` or any offset, with or
    without a fraction, ``T`` or a space, a date alone, unix seconds and unix milliseconds (as numbers or numeric text) and
    ``datetime`` values. ``None`` and the empty string give ``None``; anything else raises ``ValueError``.
``upsert(conn, rows, *, commit=True) -> int``
    ``INSERT OR REPLACE`` events and fills ``event_agents`` and ``events_text`` for them, so re-indexing is idempotent. A row
    is a mapping:

    * required: ``ts``, ``actor``, ``kind``, ``summary``, ``source``, ``producer``;
    * optional: ``sub`` (default ``""``), ``id`` (default ``event_id(source, kind, sub)``), ``ts_end``, ``agent_id``,
      ``target``, ``full`` (default 0), ``conversation_id``, ``turn_id``, ``refs`` (a dict; or ``refs_json`` text),
      ``agents`` (agent ids that the event belongs to besides ``agent_id``, which is always included) and ``text`` (the text
      that ``trace_search`` finds the event by; default the summary).

    ``summary`` is made one line of at most 200 characters and is never empty. ``kind`` and ``producer`` are checked against
    the contract. ``events_text`` is addressed by a rowid taken from the event id, and its ``id`` column holds the event id:
    search with ``events_text MATCH ?`` and join ``events_text.id`` to ``events.id``.
``get_position(conn, producer, source) -> str | None`` / ``set_position(conn, producer, source, position, *, commit=True)``
    The incremental indexing state of one source (kept as text; the producer decides what it means).
``ensure_schema(conn)``
    The tables and the version on any connection (``open_trace`` does it, with the rebuild rule, for the real file).
``delete_producer(conn, producer, *, commit=True) -> int``
    Forgets everything one producer wrote (events, their agents and search text, and its positions).
``delete_conversation(conn, producer, conversation_id, *, commit=True) -> int``
    Forgets the events of one conversation (and their ``event_agents`` and ``events_text`` rows) and its position rows.
``archive_source(provider, conversation_id, offset, length) -> str`` / ``parse_source(source) -> tuple``
    Build and split ``archive:<provider>/<conversation>#<offset>+<length>`` and ``db:<table>#<id>``.
``read_body(instance_root, source, *, persisted=None, agent_id=None) -> str | dict | None``
    The record that ``source`` names. For ``archive:`` sources: the text of the record's line in the archived
    ``payload.raw`` (the exact bytes by offset and length, decoded as UTF-8, without the trailing newline). With
    ``persisted=<file name>``: instead the text of that file from the conversation's archived ``tool-results/`` folder (a large
    tool result Claude Code moved out of the transcript). For ``db:`` sources: the table row as a dict, read from the
    operations database through a read-only connection. ``None`` when it cannot be found. ``agent_id`` only speeds up the
    search for the conversation's archive folder.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Iterable, Mapping

from qorqut_system import private_files
from qorqut_system.errors import LayerError

SCHEMA_VERSION = 1

PRODUCER_TRANSCRIPT = "transcript"
PRODUCER_RECORDS = "records"
PRODUCERS = frozenset({PRODUCER_TRANSCRIPT, PRODUCER_RECORDS})

TRANSCRIPT_KINDS = frozenset({
    "owner_message", "owner_interrupt", "session_cut", "assistant_text", "thinking", "tool_call", "agent_message_sent", "signoff_raised",
    "email_read", "browser_action", "nudge", "bootstrap_recovery", "wake", "handoff_request", "session_start",
    "system_notice",
})
RECORDS_KINDS = frozenset({
    "signoff_answered", "signoff_note", "signoff_draft_edit", "signoff_outcome", "owner_action", "agent_message",
    "thread_comment", "telegram_in", "inbox_event", "process_start", "process_end", "compaction",
})
KINDS = TRANSCRIPT_KINDS | RECORDS_KINDS

SUMMARY_MAX = 200
# The text of one event in ``events_text``: the longest message or tool input kept for search.
SEARCH_TEXT_MAX = 50_000
# The longest single record ``read_body`` returns (the archive's own record cap).
MAX_BODY_BYTES = 32 * 1024 * 1024

DB_FILE = "trace.sqlite3"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_NUMERIC = re.compile(r"^[+-]?\d+(\.\d+)?$")
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,254}")
_TABLE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")

_TABLES = ("events", "event_agents", "events_text", "index_state")
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS events (
  id              TEXT PRIMARY KEY,
  ts              TEXT NOT NULL,
  ts_end          TEXT,
  agent_id        TEXT,
  actor           TEXT NOT NULL,
  target          TEXT,
  kind            TEXT NOT NULL,
  summary         TEXT NOT NULL,
  full            INTEGER NOT NULL,
  conversation_id TEXT,
  turn_id         TEXT,
  refs_json       TEXT NOT NULL DEFAULT '{}',
  source          TEXT NOT NULL,
  producer        TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS events_kind_ts ON events(kind, ts)",
    "CREATE INDEX IF NOT EXISTS events_conv ON events(conversation_id, ts)",
    """CREATE TABLE IF NOT EXISTS event_agents (
  event_id TEXT NOT NULL, agent_id TEXT NOT NULL, PRIMARY KEY (event_id, agent_id)
) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS event_agents_agent ON event_agents(agent_id, event_id)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS events_text USING fts5(id UNINDEXED, text)",
    """CREATE TABLE IF NOT EXISTS index_state (
  producer TEXT, source TEXT, position TEXT, updated_at TEXT, PRIMARY KEY (producer, source)
)""",
)
_INSERT = ("INSERT OR REPLACE INTO events (id, ts, ts_end, agent_id, actor, target, kind, summary, full, conversation_id, "
           "turn_id, refs_json, source, producer) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


class TraceUnavailable(RuntimeError):
    """The store is missing or was written by another schema version (a read-only open never repairs it)."""


# ----- file and schema ------------------------------------------------------------------------------------------------------

def trace_path(instance_root) -> Path:
    return Path(instance_root) / "operations" / ".runtime" / DB_FILE


def open_trace(instance_root, *, readonly: bool = False) -> sqlite3.Connection:
    path = trace_path(instance_root)
    if readonly:
        if not path.is_file():
            raise TraceUnavailable("The Trace has not been built yet")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            conn.close()
            raise TraceUnavailable("The Trace was written by another version and is being rebuilt")
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _prepare(conn)
    conn.isolation_level = ""
    return conn


def _prepare(conn: sqlite3.Connection) -> None:
    """Create the tables of a new file, or drop and rebuild those of a file another schema version wrote."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        for statement in SCHEMA:
            conn.execute(statement)  # idempotent; repairs a file whose tables were removed by hand
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read again under the write lock: another connection may have rebuilt it meanwhile.
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            for name in ("events_text", "event_agents", "index_state", "events"):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            for statement in SCHEMA:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def ensure_schema(conn: sqlite3.Connection) -> None:
    """The tables and the version on any connection (a test's in-memory file). ``open_trace`` does this, with the rebuild rule,
    for the real file."""
    for statement in SCHEMA:
        conn.execute(statement)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextmanager
def transaction(conn: sqlite3.Connection):
    """One write transaction of an ``open_trace`` connection: ``BEGIN IMMEDIATE``, commit on success, roll back on error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:   # SQLite may already have rolled back (for example when the disk is full)
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


@contextmanager
def _write(conn: sqlite3.Connection, commit: bool):
    """The unit of one writer call. ``commit=True`` makes it one transaction (or finishes the caller's open one); with
    ``commit=False`` the caller owns the commit (``conn.commit()`` or ``transaction(conn)``)."""
    if conn.in_transaction or not commit:
        yield
        if commit:
            conn.commit()
        return
    with transaction(conn):
        yield


# ----- ids, times, text -----------------------------------------------------------------------------------------------------

def event_id(source: str, kind: str, sub: object = "") -> str:
    text = f"{source}|{kind}|{'' if sub is None else sub}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def norm_ts(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"not a timestamp: {value!r}")
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        moment = _from_number(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if _NUMERIC.match(text):
            moment = _from_number(float(text))
        else:
            try:
                moment = datetime.fromisoformat(text)
            except ValueError as error:
                raise ValueError(f"not a timestamp: {value!r}") from error
    else:
        raise ValueError(f"not a timestamp: {value!r}")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime(_TS_FORMAT)


def _from_number(number) -> datetime:
    # A magnitude of 1e11 or more is milliseconds (1e11 seconds is the year 5138; 1e11 ms is 1973).
    seconds = number / 1000.0 if abs(number) >= 1e11 else number
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as error:
        raise ValueError(f"not a timestamp: {number!r}") from error


def now_ts() -> str:
    return datetime.now(timezone.utc).strftime(_TS_FORMAT)


def one_line(text, limit: int = SUMMARY_MAX) -> str:
    """Whitespace collapsed to single spaces and cut to ``limit`` characters (an ellipsis marks a cut)."""
    if text is None:
        return ""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:max(limit - 1, 0)].rstrip() + "…"


def fts_rowid(event: str) -> int:
    """The rowid of an event's ``events_text`` row: 60 bits of its id, so a row is replaced or deleted without a scan."""
    return int(event[:15], 16)


# ----- writing --------------------------------------------------------------------------------------------------------------

def _row(row: Mapping) -> tuple:
    producer, kind = row["producer"], row["kind"]
    if producer not in PRODUCERS:
        raise ValueError(f"unknown producer {producer!r}")
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    actor = row["actor"]
    if not isinstance(actor, str) or not actor:
        raise ValueError("actor is required")
    source = row["source"]
    if not isinstance(source, str) or not source:
        raise ValueError("source is required")
    stamp = norm_ts(row["ts"])
    if stamp is None:
        raise ValueError("ts is required")
    ident = row.get("id") or event_id(source, kind, row.get("sub", ""))
    if row.get("refs_json") is not None:
        refs_json = row["refs_json"]
    else:
        refs_json = json.dumps(row.get("refs") or {}, ensure_ascii=False, sort_keys=True, default=str)
    summary = one_line(row.get("summary")) or kind
    agents = [agent for agent in dict.fromkeys([row.get("agent_id"), *(row.get("agents") or ())]) if agent]
    text = row.get("text")
    text = summary if text is None else str(text)[:SEARCH_TEXT_MAX]
    return ((ident, stamp, norm_ts(row.get("ts_end")), row.get("agent_id"), actor, row.get("target"), kind, summary,
             1 if row.get("full") else 0, row.get("conversation_id"), row.get("turn_id"), refs_json, source, producer),
            agents, text)


def upsert(conn: sqlite3.Connection, rows: Iterable[Mapping], *, commit: bool = True) -> int:
    """Write the events of ``rows`` (see the module docstring) with their agents and search text; return how many."""
    batch = [_row(row) for row in rows]
    if not batch:
        return 0
    # A batch may name one event twice (a provisional and a completed tool call): the last one wins.
    batch = list({item[0][0]: item for item in batch}.values())
    ids = [item[0][0] for item in batch]
    with _write(conn, commit):
        conn.executemany(_INSERT, [item[0] for item in batch])
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            conn.execute(f"DELETE FROM event_agents WHERE event_id IN ({','.join('?' * len(chunk))})", chunk)
        conn.executemany("INSERT OR IGNORE INTO event_agents (event_id, agent_id) VALUES (?,?)",
                         [(item[0][0], agent) for item in batch for agent in item[1]])
        conn.executemany("INSERT OR REPLACE INTO events_text (rowid, id, text) VALUES (?,?,?)",
                         [(fts_rowid(item[0][0]), item[0][0], item[2]) for item in batch])
    return len(batch)


def get_position(conn: sqlite3.Connection, producer: str, source: str) -> str | None:
    row = conn.execute("SELECT position FROM index_state WHERE producer=? AND source=?", (producer, source)).fetchone()
    return row[0] if row else None


def set_position(conn: sqlite3.Connection, producer: str, source: str, position, *, commit: bool = True) -> None:
    with _write(conn, commit):
        conn.execute("INSERT OR REPLACE INTO index_state (producer, source, position, updated_at) VALUES (?,?,?,?)",
                     (producer, source, str(position), now_ts()))


def delete_conversation(conn: sqlite3.Connection, producer: str, conversation_id: str, *, commit: bool = True) -> int:
    """Forget what one conversation produced: its events, their agents and search text, and its position rows
    (``archive:<provider>/<conversation>``)."""
    with _write(conn, commit):
        ids = [row[0] for row in conn.execute("SELECT id FROM events WHERE producer=? AND conversation_id=?",
                                                (producer, conversation_id))]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            conn.execute(f"DELETE FROM event_agents WHERE event_id IN ({','.join('?' * len(chunk))})", chunk)
            conn.executemany("DELETE FROM events_text WHERE rowid=?", [(fts_rowid(item),) for item in chunk])
        conn.execute("DELETE FROM events WHERE producer=? AND conversation_id=?", (producer, conversation_id))
        conn.executemany("DELETE FROM index_state WHERE producer=? AND source=?",
                         [(producer, f"archive:{provider}/{conversation_id}") for provider in ("claude", "codex")])
    return len(ids)


def delete_producer(conn: sqlite3.Connection, producer: str, *, commit: bool = True) -> int:
    """Forget everything one producer wrote: its events, their agents and search text, and its positions."""
    with _write(conn, commit):
        ids = [row[0] for row in conn.execute("SELECT id FROM events WHERE producer=?", (producer,))]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            conn.execute(f"DELETE FROM event_agents WHERE event_id IN ({','.join('?' * len(chunk))})", chunk)
            conn.executemany("DELETE FROM events_text WHERE rowid=?", [(fts_rowid(item),) for item in chunk])
        conn.execute("DELETE FROM events WHERE producer=?", (producer,))
        conn.execute("DELETE FROM index_state WHERE producer=?", (producer,))
    return len(ids)


# ----- sources and bodies ---------------------------------------------------------------------------------------------------

def archive_source(provider: str, conversation_id: str, offset: int, length: int) -> str:
    return f"archive:{provider}/{conversation_id}#{offset}+{length}"


def parse_source(source: str) -> tuple:
    """``("archive", provider, conversation_id, offset, length)`` or ``("db", table, row_id)``; ``ValueError`` otherwise."""
    if isinstance(source, str):
        if source.startswith("archive:"):
            head, _, tail = source[len("archive:"):].rpartition("#")
            provider, _, conversation = head.partition("/")
            offset, _, length = tail.partition("+")
            if provider in ("claude", "codex") and conversation and offset.isdigit() and length.isdigit():
                return ("archive", provider, conversation, int(offset), int(length))
        elif source.startswith("db:"):
            table, _, row_id = source[len("db:"):].partition("#")
            if _TABLE_NAME.fullmatch(table) and row_id:
                return ("db", table, row_id)
    raise ValueError(f"not a Trace source: {source!r}")


def _encode_component(value: str) -> str:
    from qorqut.native_archive._types import encode_component
    return encode_component(value)


def archive_folder(instance_root, provider: str, conversation_id: str, *, agent_id: str | None = None) -> Path | None:
    """The archive folder of one conversation (``…/transcripts/<provider>/<conversation>/``), or ``None``.

    The folder of an agent is named by its id, or by a fixed name for the few global agents that keep one
    (``config/global-agent-workspaces.json``); every agent folder is searched, since a conversation id is unique."""
    root = Path(instance_root)
    encoded = _encode_component(conversation_id)
    agents = root / "operations" / "agents"
    names: list[str] = []
    if agent_id:
        if _SAFE_NAME.fullmatch(agent_id):
            names.append(agent_id)
        names.extend(_workspace_names(root, agent_id))
    try:
        # Only agent folders: an agent type's folder (``<type>/sessions/...`` links) holds no transcripts of its own.
        names.extend(name for name in sorted(os.listdir(agents)) if name not in names and (agents / name / "transcripts").is_dir())
    except OSError:
        return None
    for name in names:
        folder = agents / name / "transcripts" / provider / encoded
        if (folder / "payload.raw").is_file():
            return folder
    return None


def _workspace_names(root: Path, agent_id: str) -> list[str]:
    try:
        value = json.loads((root / "config" / "global-agent-workspaces.json").read_bytes()[:8192])
        name = value.get("agents", {}).get(agent_id)
        return [name] if isinstance(name, str) and _SAFE_NAME.fullmatch(name) else []
    except (OSError, ValueError, AttributeError):
        return []


def _open_plain(path: Path):
    """A regular file opened for binary reading without following a symlink at its last part, or ``None``."""
    try:
        folder = private_files.open_folder(path.parent, follow_link=True)
    except (OSError, LayerError):
        return None
    try:
        fd = private_files.open_read(folder, path.name, nonblock=True)
    except (OSError, LayerError):
        return None
    finally:
        folder.close()
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None


def _pread(path: Path, offset: int, length: int) -> bytes | None:
    handle = _open_plain(path)
    if handle is None:
        return None
    with handle:
        try:
            handle.seek(offset)
            data = handle.read(length)
        except OSError:
            return None
    return data if len(data) == length else None


def read_body(instance_root, source: str, *, persisted: str | None = None, agent_id: str | None = None):
    try:
        parsed = parse_source(source)
    except ValueError:
        return None
    if parsed[0] == "db":
        return _read_row(instance_root, parsed[1], parsed[2])
    _, provider, conversation, offset, length = parsed
    folder = archive_folder(instance_root, provider, conversation, agent_id=agent_id)
    if folder is None:
        return None
    if persisted is not None:
        if not _SAFE_NAME.fullmatch(persisted) or persisted.startswith("."):
            return None
        path = folder / "tool-results" / persisted
        try:
            size = path.lstat().st_size
        except OSError:
            return None
        data = _pread(path, 0, min(size, MAX_BODY_BYTES))
        return None if data is None else data.decode("utf-8", "replace")
    if length > MAX_BODY_BYTES:
        return None
    data = _pread(folder / "payload.raw", offset, length)
    return None if data is None else data.decode("utf-8", "replace").rstrip("\n")


def _read_row(instance_root, table: str, row_id: str) -> dict | None:
    path = Path(instance_root) / "operations" / ".runtime" / "operations.sqlite3"
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute(f'SELECT * FROM "{table}" WHERE id = ?', (row_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return None if found is None else {key: found[key] for key in found.keys()}
