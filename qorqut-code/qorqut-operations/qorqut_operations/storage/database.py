from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import weakref

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files

from .assembly import Assembly
from .inventory import (CompiledTarget, IDENTITY_TABLE, column_names, compile_target, create_objects, describe, differences,
                        read_objects)
from .relocation import RelocationGuard, permitted
from .repositories import Repository, UNSET
from .sqlfunctions import install_sql_functions

APPLICATION_ID = 0x514F5053  # "QOPS"
LOGGER = logging.getLogger(__name__)
_UNLABELLED = ("unlabelled", None, None, None)
# (operation, request id, job id, receipt id), for the log of slow units
OBSERVATION = ContextVar("storage_operation", default=_UNLABELLED)
REQUEST_TIMING = ContextVar("request_timing", default=None)
ACTIVE_ASSEMBLY = ContextVar("storage_assembly", default=None)
UNIT_MEMO = ContextVar("storage_unit_memo", default=None)
# Called before each write unit opens: they import what its body needs, which can take longer than others may wait for the writer.
BEFORE_WRITING = []
_SLOW_UNIT_WARNING_WINDOW_SECONDS = 10.0  # per operation
_SLOW_UNIT_LAST_WARNED_AT: dict[str, float] = {}


def unit_memo():
    """A dict for the innermost open unit of work, None outside one: only for facts that the unit cannot change itself."""
    return UNIT_MEMO.get()


class RequestTiming:
    """What one HTTP request cost in storage, and what it waited for its worker threads and walked of the instruction tree.
    Units nest and overlap, so the seconds can exceed the wall time.

    Mutated in place: a unit may run on a worker thread that holds a copy of the context."""

    __slots__ = ("started", "db_seconds", "db_wait_seconds", "db_read_seconds", "db_write_seconds", "units", "read_units",
                 "write_units", "begun", "queue_seconds", "resume_seconds", "files_seconds", "_lock")

    def __init__(self):
        self.started = time.monotonic()
        self.db_seconds = self.db_wait_seconds = self.db_read_seconds = self.db_write_seconds = 0.0
        self.queue_seconds = self.resume_seconds = self.files_seconds = 0.0
        self.units = self.read_units = self.write_units = 0
        self.begun = False
        self._lock = threading.Lock()

    @property
    def untouched(self):
        return not (self.begun or self.write_units)

    def add(self, name, seconds):
        with self._lock:
            setattr(self, name, getattr(self, name) + seconds)

    def record(self, *, writable, wait, held):
        with self._lock:
            self.units += 1
            self.db_wait_seconds += wait
            self.db_seconds += held
            if writable:
                self.write_units += 1
                self.db_write_seconds += held
            else:
                self.read_units += 1
                self.db_read_seconds += held


def mark_begun():
    """The current request may have changed something from here on, so a later refusal must not say otherwise."""
    if timing := REQUEST_TIMING.get():
        timing.begun = True


class _Connection(sqlite3.Connection):
    watched = None  # (table names, schema version) that this connection's watch triggers were made for


class WriterQueue:
    """Admits this process's write units to SQLite's one writer in arrival order; SQLite's own polling can starve one."""

    REFUSED, AT_ONCE, AFTER_WAITING = range(3)
    Turn = threading.Lock  # what a waiter blocks on until the unit ahead releases it

    def __init__(self):
        self._mutex = threading.Lock()
        self._waiting = deque()
        self._held = False

    def enter(self, timeout):
        """Unless ``REFUSED``, after ``timeout`` seconds, the caller must ``leave``."""
        with self._mutex:
            if not self._held:
                self._held = True
                return self.AT_ONCE
            turn = self.Turn()
            turn.acquire()
            self._waiting.append(turn)
        if not turn.acquire(timeout=timeout):
            with self._mutex:
                if turn in self._waiting:  # else it was handed over just after the timeout, and is ours
                    self._waiting.remove(turn)
                    return self.REFUSED
        return self.AFTER_WAITING

    def leave(self):
        with self._mutex:
            if self._waiting:  # _held stays set, so that nobody overtakes the next in line
                self._waiting.popleft().release()
            else:
                self._held = False


class _WriterRequired(BaseException):
    """An optimistic unit could not have the writer. No ``Exception``: nothing failed that its body should handle."""


class _Attempt:
    """``wrote_at`` is when the first statement began that changed a row, and with it took the writer."""

    refused, wrote_at, holder = False, None, None

    def begin(self, connection, claim):
        self._connection, self._claim, self._changes = connection, claim, connection.total_changes
        self._statement_began = time.monotonic()

    def settle(self):
        if self.wrote_at is None and self._connection.total_changes != self._changes:
            self.wrote_at, self.holder = self._statement_began, self._claim()

    def run(self, call, arguments):
        if self.refused:
            raise _WriterRequired
        self.settle()  # SQLite counts the rows of a RETURNING statement only once they have been read
        if self.wrote_at is None:
            self._statement_began = time.monotonic()
        try:
            result = call(*arguments)
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
            self.refused = True
            raise _WriterRequired from exc
        self.settle()
        return result


class _Optimistic:
    """The connection of an optimistic unit, or a cursor of it."""

    def __init__(self, target, attempt):
        self._target, self._attempt = target, attempt

    def _run(self, name, arguments):
        result = self._attempt.run(getattr(self._target, name), arguments)
        return self if result is self._target else result

    def execute(self, *arguments):
        return self._run("execute", arguments)

    def executemany(self, *arguments):
        return self._run("executemany", arguments)

    def executescript(self, *arguments):
        return self._run("executescript", arguments)

    def cursor(self, *arguments, **options):
        return _Optimistic(self._target.cursor(*arguments, **options), self._attempt)

    def __iter__(self):
        return iter(self._target)

    def __getattr__(self, name):
        return getattr(self._target, name)


def _code(exc):
    return getattr(exc, "sqlite_errorcode", 0)


def _is_busy(exc):
    return _code(exc) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _busy():
    return DomainError("busy", "Operational storage is busy; retry with the same idempotency key", retryable=True)


def storage_error(exc: sqlite3.Error) -> DomainError:
    if _is_busy(exc):
        return _busy()
    if not isinstance(exc, sqlite3.IntegrityError):
        return DomainError("storage_error", "Operational storage failed")
    if getattr(exc, "sqlite_errorname", "") in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"):
        return DomainError("revision_conflict", "A conflicting resource already exists")
    return DomainError("validation_error", "Record violates a storage reference or data constraint")


_NOT_WRITTEN = frozenset({sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_FSYNC, sqlite3.SQLITE_IOERR_DIR_FSYNC,
                          sqlite3.SQLITE_IOERR_TRUNCATE, sqlite3.SQLITE_IOERR_SHMOPEN, sqlite3.SQLITE_IOERR_SHMSIZE,
                          sqlite3.SQLITE_IOERR_SHMMAP})


def could_not_write(exc: BaseException | None) -> bool:
    """Whether the disk did not take a write, which can pass by itself."""
    if not isinstance(exc, DomainError) or exc.code != "storage_error" or not isinstance(exc.__cause__, sqlite3.Error):
        return False
    code = _code(exc.__cause__)
    return code & 0xFF == sqlite3.SQLITE_FULL or code in _NOT_WRITTEN


def is_application_refusal(exc: BaseException) -> bool:
    """Whether the operation refused, not the store. ``storage_error`` uses codes of operations too, so the chain decides."""
    if not isinstance(exc, DomainError) or exc.code in ("busy", "storage_error", "storage_configuration"):
        return False
    seen = []
    while exc is not None and exc not in seen:
        if isinstance(exc, sqlite3.Error):
            return False
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return True


def _idle(connection) -> bool:
    """Whether no statement is open, such as a half-read cursor that survived a rollback and would spoil the next unit.

    SQLite refuses to redefine a function while one is; each unit of work defines this one anew anyway."""
    try:
        connection.create_function("inbox_actor", 0, lambda: None)
        return True
    except sqlite3.Error:
        return False


def active_tables(tables=None):
    if tables is not None:
        return tables
    if assembly := ACTIVE_ASSEMBLY.get():
        return assembly.tables
    raise DomainError("storage_uninitialized", "Table specifications are only available inside a unit of work")


class UnitOfWork:
    def __init__(self, database, connection, *, writable: bool, project_id=UNSET):
        self.database, self.connection = database, connection
        self.writable, self.project_id = writable, project_id
        self.actor_id = None
        self.completed_file_documents = set()
        self.history_events = {}  # of documents, waiting for this unit's verified files
        self.memo = {}  # for read units: a writer's own changes could make it stale
        self.relocation = None
        self.feed_position = None  # what the change feed had published just before this unit began
        self.watching = None  # whether the watched tables this unit writes are recorded
        # gc cannot see the callbacks in SQLite: a strong reference would keep this unit as long as the pooled connection.
        unit = weakref.ref(self)
        connection.create_function("inbox_actor", 0, lambda: getattr(unit(), "actor_id", None))
        connection.create_function("relocation_permits", 3, lambda old, new, task_id: permitted(unit(), old, new, task_id))

    def require_write(self):
        if not self.writable:
            raise DomainError("read_only", "Preparation and reads cannot change operational data")

    def has_written(self, tables) -> bool:
        """Whether this unit itself has written one of these watched tables; also when nothing records it."""
        if not self.writable:
            return False
        return not self.watching or self.connection.execute(
            f"SELECT 1 FROM {_TOUCHED} WHERE name IN (SELECT value FROM json_each(?))", (json.dumps([*tables]),)).fetchone() is not None

    def repository(self, table: str, *, project_id=UNSET) -> Repository:
        return Repository(self, table, project_id)

    @contextmanager
    def relocating(self, source, destination, task_ids):
        """Lets exactly these Tasks change scope; foreign keys are checked at the commit."""
        self.require_write()
        if self.relocation is not None:
            raise DomainError("relocation_active", "A Task relocation is already in progress in this unit of work")
        self.relocation = RelocationGuard(source, destination, frozenset(task_ids))
        self.connection.execute("PRAGMA defer_foreign_keys = ON")
        try:
            yield self.relocation
        finally:
            self.relocation = None
            self.connection.execute("PRAGMA defer_foreign_keys = OFF")

    def next_sequence(self, name: str) -> int:
        self.require_write()
        found = self.connection.execute("UPDATE change_sequences SET value = value + 1 WHERE name = ? RETURNING value", (name,)).fetchone()
        if found is None:
            raise ValueError("Unknown change sequence")
        return found[0]


def labelled(database, name):
    """``database.observe(name)`` unless an enclosing observation already names the unit and its request."""
    return database.observe(name) if OBSERVATION.get() == _UNLABELLED else nullcontext()


@dataclass(frozen=True)
class DatabaseIdentity:
    path: Path
    device: int
    inode: int

    @classmethod
    def of(cls, path):
        try:
            resolved = Path(path).resolve(strict=True)
            info = resolved.stat()
        except (OSError, TypeError, ValueError):
            raise DomainError("recovery_not_quiescent", "Recovery database identity is unavailable") from None
        return cls(resolved, info.st_dev, info.st_ino)

    def replaced(self):
        try:
            return DatabaseIdentity.of(self.path) != self
        except DomainError:
            return True


def _read_only(path):
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    install_sql_functions(connection)
    return connection


def _first(connection, statement):
    row = connection.execute(statement).fetchone()
    return row and row[0]


def _use_wal(connection):
    if _first(connection, "PRAGMA journal_mode = WAL") != "wal":
        raise DomainError("storage_configuration", "SQLite WAL mode is unavailable")


def _checksum(handle):
    return hashlib.file_digest(handle, "sha256").hexdigest()


# The TEMP table in which triggers note the watched tables that a unit changed.
_TOUCHED = "qorqut_touched"
_WATCH = "qorqut_watch_"


class Database:
    """Usable after ``initialize_target`` or ``open_existing``; nothing is ever converted."""

    POOL_SIZE = 16

    def __init__(self, path, *, assembly: Assembly, busy_timeout: float = 5.0):
        if str(path) == ":memory:":
            raise ValueError("Use an explicit local file; units of work use separate connections")
        if not isinstance(assembly, Assembly):
            raise TypeError("A Database needs the frozen Assembly built by trusted composition")
        if not 0 < busy_timeout <= 60:
            raise ValueError("Busy timeout must be positive and bounded")
        self.path, self.assembly, self.busy_timeout = Path(path).absolute(), assembly, busy_timeout
        # Known from ``enable_wal`` on; no connection is opened to another file that takes its place.
        self.served: DatabaseIdentity | None = None
        self._columns: dict[str, frozenset[str]] = {}
        self._compiled: CompiledTarget | None = None
        self._pool, self._pool_lock, self._closed = deque(), threading.Condition(), False
        self._writers = WriterQueue()
        self._holder = None  # [name] of this process's unit that has the writer; the list itself is its token

    def _replaced(self):
        return self.served is not None and self.served.replaced()

    def _connect(self):
        if self._replaced():
            raise DomainError("storage_error", "The database file was replaced while it was in use")
        connection = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None, check_same_thread=False,
                                     factory=_Connection)
        connection.row_factory = sqlite3.Row
        install_sql_functions(connection)
        # NORMAL: a commit does not wait for the disk, so a power cut can lose the last ones, but not consistency.
        for setting in ("foreign_keys = ON", "synchronous = NORMAL", f"busy_timeout = {int(self.busy_timeout * 1000)}",
                        "cache_size = -65536"):
            connection.execute("PRAGMA " + setting)
        if _first(connection, "PRAGMA foreign_keys") != 1:
            connection.close()
            raise DomainError("storage_configuration", "SQLite foreign keys are unavailable")
        return connection

    def dedicated_connection(self):
        return self._connect()

    def _acquire(self):
        with self._pool_lock:
            # Only the open connections still see a file that was replaced, so a unit waits for one of them.
            if self._pool or self._replaced() and self._pool_lock.wait_for(lambda: self._pool, self.busy_timeout):
                return self._pool.pop()
        try:
            return self._connect()
        except sqlite3.Error as exc:
            raise storage_error(exc) from exc

    def _release(self, connection, healthy):
        try:
            healthy = healthy and not connection.in_transaction
        except sqlite3.ProgrammingError:
            healthy = False
        with self._pool_lock:
            if healthy and not self._closed and len(self._pool) < self.POOL_SIZE:
                self._pool.append(connection)
                self._pool_lock.notify()
                return
        connection.close()

    def _drain_pool(self):
        with self._pool_lock:
            idle, self._pool = self._pool, deque()
        for connection in idle:
            connection.close()

    def close(self):
        with self._pool_lock:
            self._closed = True
        self._drain_pool()

    def _remember_columns(self, connection):
        self._columns = {table: frozenset(column_names(connection, table)) for table in self.assembly.tables}

    def compiled(self) -> CompiledTarget:
        if self._compiled is None:
            self._compiled = compile_target(self.assembly)
        return self._compiled

    def initialize_target(self):
        target, expected = self.assembly.target, self.compiled()  # an invalid composition fails before any file exists
        self.path.parent.mkdir(parents=True, exist_ok=True)
        created = not self.path.exists()
        with closing(self._connect()) as connection:
            try:
                if _first(connection, "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"):
                    raise DomainError("invalid_database", "Refusing to initialize a store that already has tables")
                if _first(connection, "PRAGMA application_id") not in (0, APPLICATION_ID):
                    raise DomainError("invalid_database", "Database belongs to another application")
                _use_wal(connection)
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("BEGIN IMMEDIATE")
                create_objects(connection, self.assembly)
                connection.execute(f'INSERT INTO "{IDENTITY_TABLE}" VALUES (\'target\', ?, ?, ?, ?)',
                                   (target.name, target.version, target.digest, utc_now()))
                connection.execute(f"PRAGMA user_version = {target.version}")
                connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                if problems := differences(expected.objects, read_objects(connection)):
                    raise DomainError("invalid_database", f"Created schema differs from the composition: {describe(problems)}")
                if connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise DomainError("invalid_database", "Target schema produced invalid references")
                connection.commit()
                self._remember_columns(connection)
            except BaseException as exc:
                connection.rollback()
                if isinstance(exc, sqlite3.Error):
                    raise storage_error(exc) from exc
                raise
        if created:
            private_files.set_private(self.path)
        return self

    def columns(self, table: str) -> frozenset[str]:
        if table not in self.assembly.tables:
            raise ValueError("Unknown repository")
        if table not in self._columns:
            raise self._uninitialized()
        return self._columns[table]

    @staticmethod
    def _uninitialized():
        return DomainError("storage_uninitialized", "Initialize the database before use")

    def _validate_target(self, connection, code, unsupported):
        target = self.assembly.target
        if _first(connection, "PRAGMA application_id") != APPLICATION_ID:
            raise DomainError(code, "Existing database is not an Operations target store")
        if _first(connection, "PRAGMA user_version") != target.version:
            raise DomainError("unsupported_schema", unsupported)
        objects = read_objects(connection)
        if ("table", IDENTITY_TABLE) not in objects:
            raise DomainError(code, "Existing database has no target identity")
        identity = connection.execute(f'SELECT name, version, digest FROM "{IDENTITY_TABLE}"').fetchall()
        if identity != [(target.name, target.version, target.digest)]:
            raise DomainError(code, "Existing database target identity does not match this composition")
        if problems := differences(self.compiled().objects, objects):
            raise DomainError(code, f"Existing database schema differs from the composed target: {describe(problems)}")
        for validator in self.assembly.validators:
            validator(connection)

    def open_existing(self):
        if not self.path.is_file() or any(path.is_symlink() for path in (self.path, *self.path.parents)):
            raise DomainError("invalid_database", "Existing operational database is missing or crosses a symbolic link")
        with closing(_read_only(self.path.resolve())) as connection:
            try:
                connection.execute("PRAGMA query_only = ON")
                self._validate_target(connection, "invalid_database",
                                      "Existing database is not this target schema version; no conversion is performed")
                self._remember_columns(connection)
            except sqlite3.Error as exc:
                raise DomainError("invalid_database", "Existing operational schema cannot be read") from exc
        return self

    def enable_wal(self):
        """Opens the store for serving, before any work is admitted."""
        self.open_existing()
        self._drain_pool()  # SQLite keeps the old journal mode in a connection that is open
        with closing(self._connect()) as connection:
            try:
                _use_wal(connection)
            except sqlite3.Error as exc:
                raise DomainError("storage_configuration", "Cannot enable SQLite WAL mode") from exc
        self.served = DatabaseIdentity.of(self.path)
        return self

    def _watch(self, connection):
        """Outside the transaction, whose rollback would undo the triggers. None when nothing is watched, False when it failed."""
        watched_tables = getattr(self.assembly.change_publisher, "watched_tables", None)
        names = watched_tables() if watched_tables else None
        if not names:
            return None
        try:
            # The schema version moves when a table is made, or made again without its triggers.
            state = names, _first(connection, "PRAGMA main.schema_version")
            if connection.watched != state:
                connection.execute(f"CREATE TEMP TABLE IF NOT EXISTS {_TOUCHED}(name TEXT PRIMARY KEY) WITHOUT ROWID")
                present = {name for name, in connection.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
                wanted = {f"{_WATCH}{name}_{event.lower()}": (event, name)
                          for name in names if name in present for event in ("INSERT", "UPDATE", "DELETE")}
                made = {name for name, in connection.execute(
                    "SELECT name FROM temp.sqlite_master WHERE type='trigger' AND name LIKE ?", (_WATCH + "%",))}
                for trigger in made - wanted.keys():
                    connection.execute(f'DROP TRIGGER temp."{trigger}"')
                for trigger in wanted.keys() - made:
                    event, name = wanted[trigger]
                    connection.execute(f'CREATE TEMP TRIGGER "{trigger}" AFTER {event} ON main."{name}" '
                                       f"BEGIN INSERT OR IGNORE INTO {_TOUCHED} VALUES('{name}'); END")
                connection.watched = state
            return True
        except sqlite3.Error:
            LOGGER.exception("watch_triggers_failed")
            connection.watched = None
            return False

    def _touched(self, connection, watching):
        if watching:
            try:
                names = tuple(name for name, in connection.execute(f"SELECT name FROM {_TOUCHED}"))
                if names:
                    connection.execute(f"DELETE FROM {_TOUCHED}")
                return names
            except sqlite3.Error:
                LOGGER.exception("watch_record_failed")
        return tuple(self.assembly.change_publisher.watched_tables())

    def _claim_writer(self, name):
        self._holder = holder = [name]
        return holder

    @contextmanager
    def _unit(self, *, writable, project_id=UNSET, operation=None, attempt=None):
        """With an ``attempt`` (see ``write_if_needed``) the unit opens without the writer."""
        if not self._columns:
            raise self._uninitialized()
        for load in BEFORE_WRITING if writable else ():
            load()
        name, queued = operation or OBSERVATION.get()[0], writable and attempt is None
        started, acquired, outcome, healthy, holder = time.monotonic(), None, "ok", True, None
        rival = self._holder
        turn = self._writers.enter(self.busy_timeout) if queued else None
        if turn == WriterQueue.REFUSED:
            self._report(name, True, started, None, time.monotonic(), "busy", rival)
            raise _busy()
        # The waits in the queue and for SQLite's own lock share one busy timeout.
        patience = max(self.busy_timeout - (time.monotonic() - started), .05) if turn == WriterQueue.AFTER_WAITING else None
        try:
            connection = self._acquire()
        except BaseException:
            if turn:
                self._writers.leave()
            raise
        assembly_token, memo_token = ACTIVE_ASSEMBLY.set(self.assembly), UNIT_MEMO.set({})
        try:
            connection.execute(f"PRAGMA query_only = {'OFF' if writable else 'ON'}")
            watching = self._watch(connection) if writable else None
            if patience:
                connection.execute(f"PRAGMA busy_timeout = {int(patience * 1000)}")
            # Read inside the unit it could be newer than the snapshot; this one can only be too old.
            position = getattr(self.assembly.change_publisher, "position", None)
            position = position and position()
            try:
                connection.execute("BEGIN IMMEDIATE" if queued else "BEGIN")
            finally:
                if patience:
                    connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}")
            acquired, handle, before = time.monotonic(), connection, connection.total_changes
            if queued:
                holder = self._claim_writer(name)
            elif attempt:
                attempt.begin(connection, lambda: self._claim_writer(name))
                handle = _Optimistic(connection, attempt)
            uow = UnitOfWork(self, handle, writable=writable, project_id=project_id)
            uow.feed_position, uow.watching = position, watching
            yield uow
            publisher = self.assembly.change_publisher if writable else None
            captured, touched = publisher and publisher.capture(handle), ()
            if writable:
                for finalizer in self.assembly.finalizers:
                    finalizer(uow)
            if attempt and attempt.refused:  # the body swallowed the refusal and went on
                raise _WriterRequired
            if watching is not None and connection.total_changes != before:
                touched = self._touched(connection, watching)
            connection.commit()
            if publisher:
                try:
                    publisher.publish_commit(
                        captured=captured, operation=name, project_id=None if project_id is UNSET else project_id,
                        wrote=connection.total_changes != before, **({"touched_tables": touched} if touched else {}))
                except Exception:  # the unit is durable already
                    LOGGER.exception("change_publish_failed operation=%s", name)
        except sqlite3.Error as exc:
            failure, healthy = storage_error(exc), False
            outcome = failure.code
            connection.rollback()
            raise failure from exc
        except BaseException as exc:
            abandoned = attempt is not None and (attempt.refused or isinstance(exc, _WriterRequired))
            outcome, healthy = "writer_required" if abandoned else "rolled_back", False
            connection.rollback()
            # Any other error may have stopped anywhere, so its connection is not reused.
            healthy = (abandoned or is_application_refusal(exc)) and _idle(connection)
            raise
        finally:
            ACTIVE_ASSEMBLY.reset(assembly_token)
            UNIT_MEMO.reset(memo_token)
            if attempt and acquired is not None:
                if not attempt.refused:
                    try:
                        attempt.settle()
                    except sqlite3.Error:
                        pass
                holder = attempt.holder
            self._release(connection, healthy)
            if holder is not None and self._holder is holder:
                self._holder = None
            if turn:
                self._writers.leave()
            ended = time.monotonic()
            if attempt:  # one that never wrote was a read unit in effect
                self._report(name, attempt.wrote_at is not None, started, acquired, ended, outcome, rival,
                             0 if attempt.wrote_at is None else ended - attempt.wrote_at)
            else:
                self._report(name, writable, started, acquired, ended, outcome, rival)

    @staticmethod
    def _report(name, writable, started, acquired, ended, outcome, rival, blocking=None):
        """``blocking`` is how long the unit kept the writer, if not all its time."""
        wait, held = (ended - started, 0) if acquired is None else (acquired - started, ended - acquired)
        if timing := REQUEST_TIMING.get():
            timing.record(writable=writable, wait=wait, held=held)
        if outcome == "writer_required":  # the unit that repeats it is the one that waits and holds
            return
        if blocking is None:
            blocking = held
        if max(wait, blocking) < .25 and outcome != "busy":
            return
        warned_at = _SLOW_UNIT_LAST_WARNED_AT.get(name)
        if warned_at is None or ended - warned_at >= _SLOW_UNIT_WARNING_WINDOW_SECONDS:
            _SLOW_UNIT_LAST_WARNED_AT[name] = ended
            LOGGER.warning("storage_transaction operation=%s request_id=%s job_id=%s receipt_id=%s "
                           "wait_ms=%.1f hold_ms=%.1f outcome=%s%s", name, *OBSERVATION.get()[1:], wait * 1000, blocking * 1000,
                           outcome, f" holder={rival[0] if rival else 'unknown'}" if wait >= 1 else "")

    @contextmanager
    def observe(self, operation, request_id=None, *, job_id=None, receipt_id=None):
        """Names the units inside for the log, which gets only plain names and ids."""
        def known(value, pattern, otherwise=None):
            return value if isinstance(value, str) and re.fullmatch(pattern, value) else otherwise

        token = OBSERVATION.set((known(operation, "[a-z_.]{1,100}", "unknown"),
                                 *(known(value, "[0-9a-f-]{36}") for value in (request_id, job_id, receipt_id))))
        try:
            yield
        finally:
            OBSERVATION.reset(token)

    def read(self, *, project_id=UNSET):
        return self._unit(writable=False, project_id=project_id)

    def transaction(self, *, project_id=UNSET, operation=None):
        return self._unit(writable=True, project_id=project_id, operation=operation)

    def write_if_needed(self, body, *, project_id=UNSET, operation=None):
        """The result of ``body(uow)``, for frequent work that seldom writes: only its first write takes the writer.

        When the writer is not free then, or anything was committed meanwhile, the body is rolled back and run again."""
        attempt = _Attempt()
        try:
            with self._unit(writable=True, project_id=project_id, operation=operation, attempt=attempt) as uow:
                return body(uow)
        except _WriterRequired:
            pass
        except Exception:
            if not attempt.refused:  # else the error only describes the abandoned attempt
                raise
        with self.transaction(project_id=project_id, operation=operation) as uow:
            return body(uow)

    def validate_snapshot(self, path):
        with closing(_read_only(Path(path).resolve(strict=True))) as connection:
            try:
                self._validate_target(connection, "invalid_backup", "Snapshot schema is unsupported")
                if _first(connection, "PRAGMA integrity_check") != "ok":
                    raise DomainError("invalid_backup", "Snapshot failed integrity validation")
                if connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise DomainError("invalid_backup", "Snapshot contains invalid references")
                return {"schema_version": self.assembly.target.version,
                        "record_counts": {table: _first(connection, f'SELECT COUNT(*) FROM "{table}"') for table in self.assembly.tables}}
            except sqlite3.Error as exc:
                raise DomainError("invalid_backup", "Snapshot cannot be read") from exc

    def _publish_snapshot(self, source, destination, timeout):
        destination = Path(destination).absolute()
        private_files.make_private_folders(destination.parent)
        exists = DomainError("backup_exists", "Snapshot destination already exists")
        if destination.exists():
            raise exists
        descriptor, name = private_files.make_temporary_file(destination.parent, prefix=".snapshot-", suffix=".sqlite3")
        os.close(descriptor)
        temporary, deadline = Path(name), time.monotonic() + timeout

        def progress(*_):
            if time.monotonic() > deadline:
                raise DomainError("busy", "Snapshot exceeded its bounded deadline", retryable=True)

        try:
            with closing(sqlite3.connect(temporary)) as target:
                source.backup(target, pages=128, progress=progress, sleep=0.05)
            metadata = self.validate_snapshot(temporary)
            with temporary.open("rb+") as handle:  # Windows flushes only a file that is open for writing
                os.fsync(handle.fileno())
                checksum = _checksum(handle)
            private_files.link_entry(temporary.parent, temporary.name, destination.name, follow_symlinks=True)
            private_files.sync_folder(destination.parent)
        except FileExistsError as exc:
            raise exists from exc
        finally:
            temporary.unlink(missing_ok=True)
        return {"path": str(destination), "checksum": checksum, **metadata}

    def backup(self, destination, *, timeout=60.0):
        if not self._columns:
            raise self._uninitialized()
        with closing(self._connect()) as connection:
            try:
                return self._publish_snapshot(connection, destination, timeout)
            except sqlite3.Error as exc:
                raise storage_error(exc) from exc

    def restore(self, snapshot, destination, *, expected_checksum=None):
        snapshot = Path(snapshot).resolve(strict=True)
        self.validate_snapshot(snapshot)
        if expected_checksum is not None:
            with snapshot.open("rb") as handle:
                if _checksum(handle) != expected_checksum:
                    raise DomainError("invalid_backup", "Snapshot checksum does not match")
        with closing(_read_only(snapshot)) as source:
            self._publish_snapshot(source, destination, 60.0)
        return Database(destination, assembly=self.assembly, busy_timeout=self.busy_timeout).open_existing()
