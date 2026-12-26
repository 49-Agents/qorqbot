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
PROVIDERS = ("claude", "codex")
# Kinds of the producer records -> whether a page shows the event's whole text by default.
RECORDS_FULL = {"signoff_answered": 1, "signoff_note": 1, "signoff_draft_edit": 1, "signoff_outcome": 0, "owner_action": 1,
                "agent_message": 1, "thread_comment": 1, "telegram_in": 1, "inbox_event": 0, "process_start": 0,
                "process_end": 0, "compaction": 0}
KINDS = {"owner_message", "owner_interrupt", "session_cut", "assistant_text", "thinking", "tool_call", "agent_message_sent",
         "signoff_raised", "email_read", "browser_action", "nudge", "bootstrap_recovery", "wake", "handoff_request",
         "session_start", "system_notice", *RECORDS_FULL}
SUMMARY_MAX = 200
SEARCH_TEXT_MAX = 50_000
MAX_BODY_BYTES = 32 * 1024 * 1024
TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,254}")

# SQLite stores this text in the file, so it stays byte for byte, blanks included.
SCHEMA = (
    ("TABLE", """events (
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
)"""),
    ("INDEX", "events_ts ON events(ts)"),
    ("INDEX", "events_kind_ts ON events(kind, ts)"),
    ("INDEX", "events_conv ON events(conversation_id, ts)"),
    ("TABLE", """event_agents (
  event_id TEXT NOT NULL, agent_id TEXT NOT NULL, PRIMARY KEY (event_id, agent_id)
) WITHOUT ROWID"""),
    ("INDEX", "event_agents_agent ON event_agents(agent_id, event_id)"),
    ("VIRTUAL TABLE", "events_text USING fts5(id UNINDEXED, text)"),
    ("TABLE", """index_state (
  producer TEXT, source TEXT, position TEXT, updated_at TEXT, PRIMARY KEY (producer, source)
)"""),
)


class TraceUnavailable(RuntimeError):
    pass


def trace_path(instance_root) -> Path:
    return Path(instance_root, "operations", ".runtime", "trace.sqlite3")


def _connect(path, **options) -> sqlite3.Connection:
    conn = sqlite3.connect(path, **options)
    conn.row_factory = sqlite3.Row
    return conn


def _current(conn) -> bool:
    return conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def _create(conn) -> None:
    for what, text in SCHEMA:
        conn.execute(f"CREATE {what} IF NOT EXISTS {text}")


def open_trace(instance_root, *, readonly: bool = False) -> sqlite3.Connection:
    path = trace_path(instance_root)
    if readonly:
        if not path.is_file():
            raise TraceUnavailable("The Trace has not been built yet")
        conn = _connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=30)
        if not _current(conn):
            conn.close()
            raise TraceUnavailable("The Trace was written by another version and is being rebuilt")
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(path, timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if _current(conn):
        _create(conn)  # puts back a table removed by hand, without a write when none is missing
    else:
        with transaction(conn):
            if not _current(conn):  # another connection may have rebuilt it before this one got the lock
                for name in ("events_text", "event_agents", "index_state", "events"):
                    conn.execute(f"DROP TABLE IF EXISTS {name}")
                ensure_schema(conn)
    conn.isolation_level = ""
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    _create(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:  # SQLite rolls back by itself on some errors, a full disk for example
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


@contextmanager
def _write(conn, commit):
    """One transaction, or a part of the caller's open one, which ``commit`` ends."""
    if commit and not conn.in_transaction:
        with transaction(conn):
            yield
    else:
        yield
        if commit:
            conn.commit()


def event_id(source: str, kind: str, sub: object = "") -> str:
    return hashlib.sha256(f"{source}|{kind}|{'' if sub is None else sub}".encode()).hexdigest()[:32]


def norm_ts(value) -> str | None:
    found = value.strip() if isinstance(value, str) else value
    if found is None or found == "":
        return None
    if isinstance(found, str) and re.fullmatch(r"[+-]?\d+(\.\d+)?", found):
        value = found = float(found)
    seconds = isinstance(found, (int, float)) and not isinstance(found, bool)
    if seconds and abs(found) >= 1e11:  # milliseconds: 1e11 s is the year 5138, 1e11 ms is 1973
        found = found / 1000
    try:
        if seconds:
            found = datetime.fromtimestamp(found, timezone.utc)
        elif isinstance(found, str):
            found = datetime.fromisoformat(found)
        elif not isinstance(found, datetime):
            raise ValueError
    except (OverflowError, OSError, ValueError) as error:
        raise ValueError(f"not a timestamp: {value!r}") from error
    if found.tzinfo is None:
        found = found.replace(tzinfo=timezone.utc)
    return found.astimezone(timezone.utc).strftime(TS_FORMAT)


def now_ts() -> str:
    return norm_ts(datetime.now(timezone.utc))


def offset_text(moment: datetime) -> str:
    """``+hh:mm``"""
    offset = moment.strftime("%z") or "+0000"
    return f"{offset[:3]}:{offset[3:5]}"


def one_line(text, limit: int = SUMMARY_MAX) -> str:
    flat = "" if text is None else " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:max(limit - 1, 0)].rstrip() + "…"


def loads(text):
    """The JSON value, or ``None`` for no text or text that is no JSON."""
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


def loads_dict(text) -> dict:
    found = loads(text)
    return found if isinstance(found, dict) else {}


def part(value, key) -> dict:
    """``value[key]`` when both are dicts, else an empty dict."""
    found = value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, dict) else {}


def fts_rowid(event: str) -> int:
    return int(event[:15], 16)


def _prepared(row: Mapping) -> tuple:
    """The values of the ``events`` row, the agents of the event and its search text."""
    producer, kind = row["producer"], row["kind"]
    if producer not in (PRODUCER_TRANSCRIPT, PRODUCER_RECORDS):
        raise ValueError(f"unknown producer {producer!r}")
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    for name in ("actor", "source"):
        if not row[name] or not isinstance(row[name], str):
            raise ValueError(f"{name} is required")
    ts = norm_ts(row["ts"])
    if ts is None:
        raise ValueError("ts is required")
    get = row.get
    refs = get("refs_json")
    if refs is None:
        refs = json.dumps(get("refs") or {}, ensure_ascii=False, sort_keys=True, default=str)
    summary = one_line(get("summary")) or kind
    text = summary if get("text") is None else str(row["text"])[:SEARCH_TEXT_MAX]
    return ((get("id") or event_id(row["source"], kind, get("sub", "")), ts, norm_ts(get("ts_end")), get("agent_id"),
             row["actor"], get("target"), kind, summary, int(bool(get("full"))), get("conversation_id"), get("turn_id"), refs,
             row["source"], producer),
            {agent for agent in (get("agent_id"), *(get("agents") or ())) if agent}, text)


def upsert(conn: sqlite3.Connection, rows: Iterable[Mapping], *, commit: bool = True) -> int:
    # An event named twice (a call first pending, then complete) counts once and the last row wins.
    batch = {values[0]: (values, agents, text) for values, agents, text in map(_prepared, rows)}
    if batch:
        with _write(conn, commit):
            conn.executemany(f"INSERT OR REPLACE INTO events VALUES ({','.join('?' * 14)})",
                             [values for values, _, _ in batch.values()])
            conn.executemany("DELETE FROM event_agents WHERE event_id=?", [(ident,) for ident in batch])
            conn.executemany("INSERT INTO event_agents VALUES (?,?)",
                             [(ident, agent) for ident, (_, agents, _) in batch.items() for agent in agents])
            conn.executemany("INSERT OR REPLACE INTO events_text (rowid, id, text) VALUES (?,?,?)",
                             [(fts_rowid(ident), ident, text) for ident, (_, _, text) in batch.items()])
    return len(batch)


def get_position(conn: sqlite3.Connection, producer: str, source: str) -> str | None:
    row = conn.execute("SELECT position FROM index_state WHERE producer=? AND source=?", (producer, source)).fetchone()
    return row[0] if row else None


def set_position(conn: sqlite3.Connection, producer: str, source: str, position, *, commit: bool = True) -> None:
    with _write(conn, commit):
        conn.execute("INSERT OR REPLACE INTO index_state VALUES (?,?,?,?)", (producer, source, str(position), now_ts()))


def _forget(conn, commit, producer, events="", conversation=(), sources="", positions=()) -> int:
    """Deletes a producer's events and positions; ``events`` and ``sources`` narrow the two with SQL and its parameters."""
    chosen = f"FROM events WHERE producer=?{events}", (producer, *conversation)
    with _write(conn, commit):
        ids = [row[0] for row in conn.execute("SELECT id " + chosen[0], chosen[1])]
        conn.executemany("DELETE FROM event_agents WHERE event_id=?", [(ident,) for ident in ids])
        conn.executemany("DELETE FROM events_text WHERE rowid=?", [(fts_rowid(ident),) for ident in ids])
        conn.execute("DELETE " + chosen[0], chosen[1])
        conn.execute(f"DELETE FROM index_state WHERE producer=?{sources}", (producer, *positions))
    return len(ids)


def delete_conversation(conn: sqlite3.Connection, producer: str, conversation_id: str, *, commit: bool = True) -> int:
    return _forget(conn, commit, producer, " AND conversation_id=?", (conversation_id,), " AND source IN (?,?)",
                   [f"archive:{provider}/{conversation_id}" for provider in PROVIDERS])


def delete_producer(conn: sqlite3.Connection, producer: str, *, commit: bool = True) -> int:
    return _forget(conn, commit, producer)


def archive_source(provider: str, conversation_id: str, offset: int, length: int) -> str:
    return f"archive:{provider}/{conversation_id}#{offset}+{length}"


def parse_source(source: str) -> tuple:
    """``("archive", provider, conversation, offset, length)`` or ``("db", table, row id)``."""
    if isinstance(source, str):
        scheme, _, rest = source.partition(":")
        if scheme == "archive":
            head, _, span = rest.rpartition("#")
            provider, _, conversation = head.partition("/")
            offset, _, length = span.partition("+")
            if provider in PROVIDERS and conversation and offset.isdigit() and length.isdigit():
                return scheme, provider, conversation, int(offset), int(length)
        table, _, row_id = rest.partition("#")
        if scheme == "db" and row_id and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", table):
            return scheme, table, row_id
    raise ValueError(f"not a Trace source: {source!r}")


def archive_folder(instance_root, provider: str, conversation_id: str, *, agent_id: str | None = None) -> Path | None:
    from qorqut.native_archive._types import encode_component

    agents = Path(instance_root, "operations", "agents")
    names = []
    if agent_id:  # its folder is named by the id, or by a fixed workspace name for some global agents
        names.append(agent_id)
        try:
            config = json.loads(Path(instance_root, "config", "global-agent-workspaces.json").read_bytes()[:8192])
            names.append(config.get("agents", {}).get(agent_id))
        except (OSError, ValueError, AttributeError):
            pass
        names = [name for name in names if isinstance(name, str) and SAFE_NAME.fullmatch(name)]
    try:
        names += [name for name in sorted(os.listdir(agents)) if name not in names and (agents / name / "transcripts").is_dir()]
    except OSError:
        return None
    folders = (agents / name / "transcripts" / provider / encode_component(conversation_id) for name in names)
    return next((folder for folder in folders if (folder / "payload.raw").is_file()), None)


def _open_plain(path: Path):
    """A binary reader of a regular file, or ``None``; a symlink as the last part of the path is refused."""
    try:
        folder = private_files.open_folder(path.parent, follow_link=True)
        try:
            fd = private_files.open_read(folder, path.name, nonblock=True)
        finally:
            folder.close()
    except (OSError, LayerError):
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return os.fdopen(fd, "rb")
    except OSError:
        pass
    os.close(fd)
    return None


def _read_span(path: Path, offset: int, length: int) -> str | None:
    handle = _open_plain(path)
    if handle is None:
        return None
    with handle:
        try:
            handle.seek(offset)
            data = handle.read(length)
        except OSError:
            return None
    return data.decode("utf-8", "replace") if len(data) == length else None


def read_body(instance_root, source: str, *, persisted: str | None = None, agent_id: str | None = None):
    """The transcript line (or the ``persisted`` tool-results file beside it) as text, or the operations row as a dict."""
    try:
        scheme, *place = parse_source(source)
    except ValueError:
        return None
    if scheme == "db":
        return _read_row(instance_root, *place)
    provider, conversation, offset, length = place
    folder = archive_folder(instance_root, provider, conversation, agent_id=agent_id)
    if folder is None:
        return None
    if persisted is None:
        text = _read_span(folder / "payload.raw", offset, length) if length <= MAX_BODY_BYTES else None
        return text and text.rstrip("\n")
    if not SAFE_NAME.fullmatch(persisted):
        return None
    path = folder / "tool-results" / persisted
    try:
        return _read_span(path, 0, min(path.lstat().st_size, MAX_BODY_BYTES))
    except OSError:
        return None


def _read_row(instance_root, table: str, row_id: str) -> dict | None:
    path = trace_path(instance_root).with_name("operations.sqlite3")
    if not path.is_file():
        return None
    try:
        conn = _connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute(f'SELECT * FROM "{table}" WHERE id = ?', (row_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return dict(row) if row else None
