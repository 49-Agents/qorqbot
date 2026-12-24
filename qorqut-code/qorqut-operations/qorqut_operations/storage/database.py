"""Explicit SQLite units of work over one composed, frozen target schema.

Construction is inert: it touches no file. A store is created only by the explicit ``initialize_target``
(an isolated empty instance or a test) and is later opened by ``open_existing``, which validates the stored
target identity without creating or converting anything. There is no migration chain and no reader for an
older format; an incompatible store is refused.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import re
import weakref

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files
from .assembly import Assembly
from .inventory import CompiledTarget, IDENTITY_DDL, IDENTITY_TABLE, compile_target, describe, differences, read_objects
from .relocation import RelocationGuard, permitted
from .repositories import Repository, UNSET
from .sqlfunctions import install_sql_functions

# Distinct from the deployed v1 application ID ('BZLK'): a v1 database is never accepted as a target store.
APPLICATION_ID = 0x514F5053  # 'QOPS'
LOGGER = logging.getLogger(__name__)
OBSERVATION = ContextVar('storage_operation', default=('unlabelled', None, None, None))
REQUEST_TIMING = ContextVar('request_timing', default=None)
# The catalog of the unit running on this thread/task, so catalog-dependent helpers that keep their v1
# signatures (``ref``, ``record_key``, ``PlanBuilder``) resolve the same table specs as the repositories.
ACTIVE_ASSEMBLY = ContextVar('storage_assembly', default=None)
# What the innermost unit of work open on this thread/task has already worked out (see ``unit_memo``).
UNIT_MEMO = ContextVar('storage_unit_memo', default=None)


def unit_memo():
    """A dictionary that exists exactly as long as the innermost open unit of work, or ``None`` outside one.

    One operation asks the same question many times inside its unit: which workspace an identity owns, whether a
    published package is still the bytes that were validated. Each answer costs file system calls, and inside a
    write unit that is time every other writer waits. The answer may be kept here for the rest of the unit and no
    longer: the next unit starts empty and asks again, so nothing is trusted for longer than the one operation
    that established it. Keys name their owner (``(owner, kind, ...)``) so unrelated callers cannot collide.

    Only for facts the unit itself cannot change. A value read from this unit's own tables is not one of them."""
    return UNIT_MEMO.get()

# Throttle for the `storage_transaction` slow-unit warning below: at most one
# line per operation name per this many seconds, so a poll burst hitting the
# same slow operation repeatedly does not flood the log. Plain dict, no lock:
# writes are already serialized by SQLite and a little slop under concurrent
# reads is acceptable.
_SLOW_UNIT_WARNING_WINDOW_SECONDS = 10.0
_SLOW_UNIT_LAST_WARNED_AT: dict[str, float] = {}


class RequestTiming:
    """Accumulates per-HTTP-request storage cost for the owner Server-Timing header.

    Mutated in place, never re-`.set()`: `_unit` can run inside
    `anyio.to_thread.run_sync`, which executes on a worker thread holding a
    *copy* of the context, so a `.set()` there would be invisible once the
    call returns to the event loop. Mutating the one shared object is
    visible on both sides.

    Every figure is a sum over the units recorded for the request, in seconds
    or counts. Units can nest (a read inside a write) or run on several
    threads at once, so the durations may overlap one another and can exceed
    the request's wall time: never subtract them from it. Nothing here is SQL
    execution time.

    * ``db_seconds``: time each unit was held, from its transaction opening to
      its release (commit or rollback, finalizers and publication included).
    * ``db_read_seconds`` / ``db_write_seconds``: the same hold time, split by
      read or write unit; the two always add up to ``db_seconds``.
    * ``db_wait_seconds``: time each unit spent opening its transaction (a
      writer's turn in this process's writer queue and its lock wait, both
      under the busy timeout, plus connection checkout and the two statements
      that open it). A unit whose transaction never opened records its whole
      wait, with no hold time.
    * ``units`` = ``read_units`` + ``write_units``, including units that failed.
      A unit run through ``Database.write_if_needed`` counts as a write unit
      only when it changed a row; an attempt it had to repeat counts as a read.

    No SQL text, operation name, argument or row content is kept.
    """
    __slots__ = ('started', 'db_seconds', 'units', 'db_wait_seconds', 'db_read_seconds', 'db_write_seconds',
                 'read_units', 'write_units', 'begun', '_lock')

    def __init__(self):
        self.started = time.monotonic()
        self.db_seconds = 0.0
        self.units = 0
        self.db_wait_seconds = 0.0
        self.db_read_seconds = 0.0
        self.db_write_seconds = 0.0
        self.read_units = 0
        self.write_units = 0
        self.begun = False    # see ``mark_begun``
        # Units of one request may finish on different worker threads; `+=` on an attribute is not atomic.
        self._lock = threading.Lock()

    @property
    def untouched(self):
        """Nothing was changed for this request: no unit that can write was opened, and nothing called ``mark_begun``."""
        return not self.begun and not self.write_units

    def record(self, *, writable, wait, held):
        """Add one finished unit: its transaction-open wait and its hold time, both in seconds."""
        with self._lock:
            self.units += 1
            self.db_seconds += held
            self.db_wait_seconds += wait
            if writable:
                self.write_units += 1
                self.db_write_seconds += held
            else:
                self.read_units += 1
                self.db_read_seconds += held


def mark_begun():
    """The current HTTP request, if there is one, may have changed something from here on: a later refusal must not say that
    nothing was done. Admission calls it for every writer unit it lets in; whatever acts without admission and outside the
    database calls it before it acts, if its request can still be refused after that."""
    timing = REQUEST_TIMING.get()
    if timing is not None:
        timing.begun = True


# The write units of a process tell the change feed which of its watched tables a commit changed (see ``Database._unit``).
# Each connection keeps a TEMP table of table names and, for every watched table that exists, three TEMP triggers (insert,
# update, delete) that add the table's name to it. TEMP objects belong to the connection and never touch the database file;
# the table is part of the unit's transaction, so a rolled back unit leaves nothing in it.
WATCH_RECORD = "qorqut_touched"
WATCH_TRIGGER_PREFIX = "qorqut_watch_"
WATCH_OPERATIONS = ("INSERT", "UPDATE", "DELETE")


class _Connection(sqlite3.Connection):
    """A pooled connection that remembers what watch triggers it was last given (see ``Database._watch``)."""
    watched = None   # (the change feed's watched names, the file's schema version) the triggers were made for


class WriterQueue:
    """First come, first served admission to SQLite's one writer, for the write units of this process.

    SQLite makes a writer that finds the lock taken sleep and try again, in steps that grow to a tenth of a second,
    and whoever tries first after a release wins. A unit that has waited longest therefore tries least often, and
    under steady write traffic it can lose every round until its busy timeout fails it. Writers of one process have
    no need to poll each other: they queue here, in arrival order, and the next one is woken the moment the unit
    ahead of it releases. SQLite's own wait still applies beneath this, to writers in other processes and to a unit
    that took the writer without queueing (``Database.write_if_needed``).

    Nothing here makes a unit wait longer than before: ``enter`` gives up after the same busy timeout, the caller
    then fails exactly as it did when SQLite refused it, and a unit that did wait here spends only the rest of that
    timeout on SQLite's lock. In particular a write unit opened inside another one on the same thread still fails
    after the timeout rather than waiting for itself."""

    REFUSED, AT_ONCE, AFTER_WAITING = 0, 1, 2
    Turn = threading.Lock  # what one waiter blocks on until the unit ahead hands the turn over

    def __init__(self):
        self._mutex = threading.Lock()
        self._held = False
        self._waiting = deque()

    def enter(self, timeout):
        """Take this caller's turn, waiting up to ``timeout`` seconds for it. Returns ``AT_ONCE``, ``AFTER_WAITING``
        or ``REFUSED`` (zero) when it gave up; only a caller that was not refused calls ``leave``."""
        with self._mutex:
            if not self._held:
                self._held = True
                return self.AT_ONCE
            turn = self.Turn()
            turn.acquire()
            self._waiting.append(turn)
        if turn.acquire(timeout=timeout):
            return self.AFTER_WAITING
        with self._mutex:
            try:
                self._waiting.remove(turn)
            except ValueError:
                # ``leave`` handed the turn over between the timeout and this check: it is ours, so use it.
                return self.AFTER_WAITING
        return self.REFUSED

    def leave(self):
        """Pass the turn to the unit that has waited longest, or free it. ``_held`` stays set across a hand-over,
        so a caller arriving at that moment queues behind those already waiting instead of overtaking them."""
        with self._mutex:
            if self._waiting:
                self._waiting.popleft().release()
            else:
                self._held = False


class _WriterRequired(BaseException):
    """A unit that had not taken the writer needed it and could not have it at once; it is run again holding it.

    Deliberately not an ``Exception``: the code being run has handlers that log, defer or compensate when a step
    fails, and none of that is true here. Nothing failed. The attempt is abandoned where it stands, its transaction
    is rolled back, and ``Database.write_if_needed`` repeats the whole body inside an ordinary write unit."""


class _Attempt:
    """What one optimistic unit learned: whether its write was refused, and when it first changed a row."""
    __slots__ = ("refused", "wrote_at")

    def __init__(self):
        self.refused = False
        self.wrote_at = None


def _refusal(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class _OptimisticCursor:
    """A cursor of an optimistic unit: the same refusal handling for statements run through it."""
    __slots__ = ("_owner", "_cursor")

    def __init__(self, owner, cursor):
        self._owner, self._cursor = owner, cursor

    def execute(self, *arguments):
        self._owner._run(self._cursor.execute, arguments)
        return self

    def executemany(self, *arguments):
        self._owner._run(self._cursor.executemany, arguments)
        return self

    def executescript(self, *arguments):
        self._owner._run(self._cursor.executescript, arguments)
        return self

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _OptimisticConnection:
    """The connection of a write unit that has not taken the writer.

    The unit opened with a plain ``BEGIN``, so it reads from a snapshot like any read unit and SQLite takes the
    writer for it with its first write statement. SQLite grants that only if nobody is writing and nobody has
    committed since the snapshot was taken; it refuses at once otherwise, because waiting could not make the
    snapshot current again. A refusal marks the attempt and abandons it (``_WriterRequired``), and from then on
    every statement is refused the same way, so no handler in the code being run can carry on in a transaction
    that is going to be discarded. Everything else is the underlying connection.

    ``claim`` runs once, the moment the first write takes the writer, and returns the token that marks this unit as
    the holder: from then until its release, a unit that waits for the writer can name it."""
    __slots__ = ("_connection", "_attempt", "_changes", "_began", "_claim", "holder_token")

    def __init__(self, connection, attempt, claim=None):
        self._connection, self._attempt = connection, attempt
        self._changes = connection.total_changes
        self._began = time.monotonic()
        self._claim, self.holder_token = claim, None

    def _took(self, when):
        """The first write took the writer: note when, and register this unit as its holder once."""
        self._attempt.wrote_at = when
        if self._claim is not None:
            claim, self._claim = self._claim, None
            self.holder_token = claim()

    def _run(self, call, arguments):
        attempt = self._attempt
        if attempt.refused:
            raise _WriterRequired()
        if attempt.wrote_at is None:
            if self._connection.total_changes != self._changes:
                # The statement before this one wrote; SQLite counted its rows only once they had been read back.
                self._took(self._began)
            else:
                self._began = time.monotonic()
        try:
            result = call(*arguments)
        except sqlite3.OperationalError as exc:
            if not _refusal(exc):
                raise
            attempt.refused = True
            raise _WriterRequired() from exc
        self.settle()
        return result

    def settle(self):
        """Note when this unit first changed a row: it has held the writer since that statement began. A statement
        that takes the writer without changing anything is not seen here, which only makes the unit look idle."""
        if self._attempt.wrote_at is None and self._connection.total_changes != self._changes:
            self._took(self._began)

    def execute(self, *arguments):
        return self._run(self._connection.execute, arguments)

    def executemany(self, *arguments):
        return self._run(self._connection.executemany, arguments)

    def executescript(self, *arguments):
        return self._run(self._connection.executescript, arguments)

    def cursor(self, *arguments, **options):
        return _OptimisticCursor(self, self._connection.cursor(*arguments, **options))

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _busy():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
    return error


# What SQLite raises when its busy timeout ends, for the writer queue to fail a unit the same way.
_BUSY = _busy()


def storage_error(exc: sqlite3.Error) -> DomainError:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return DomainError("busy", "Operational storage is busy; retry with the same idempotency key", retryable=True)
    if isinstance(exc, sqlite3.IntegrityError):
        name = getattr(exc, "sqlite_errorname", "")
        if name in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"):
            return DomainError("revision_conflict", "A conflicting resource already exists")
        return DomainError("validation_error", "Record violates a storage reference or data constraint")
    return DomainError("storage_error", "Operational storage failed")


# SQLite's answers when the disk did not take a write: it is full, or a write, a sync or the shared-memory file failed.
_NOT_WRITTEN = frozenset({sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_FSYNC, sqlite3.SQLITE_IOERR_DIR_FSYNC,
                          sqlite3.SQLITE_IOERR_TRUNCATE, sqlite3.SQLITE_IOERR_SHMOPEN, sqlite3.SQLITE_IOERR_SHMSIZE,
                          sqlite3.SQLITE_IOERR_SHMMAP})


def could_not_write(exc: BaseException | None) -> bool:
    """True for a ``storage_error`` that means only that the disk did not take the write, which can pass by itself. A busy or
    damaged store, a read that failed and a refusal are not that."""
    cause = exc.__cause__ if isinstance(exc, DomainError) and exc.code == "storage_error" else None
    code = getattr(cause, "sqlite_errorcode", 0) if isinstance(cause, sqlite3.Error) else 0
    return code & 0xFF == sqlite3.SQLITE_FULL or code in _NOT_WRITTEN


# ``DomainError`` codes that always stand for the store failing, not for the operation refusing. ``storage_error`` is
# SQLite's generic failure; ``busy`` is also raised without a cause when a nested unit gives up waiting for the writer.
_STORAGE_CODES = frozenset({"busy", "storage_error", "storage_configuration"})


def is_application_refusal(exc: BaseException) -> bool:
    """True for a ``DomainError`` that is the operation refusing (forbidden, archived, stale, not found, ...).

    False for anything that stands for a storage failure: a code in ``_STORAGE_CODES``, or any ``sqlite3.Error`` in its
    cause or context chain. ``storage_error`` turns every SQLite failure into a ``DomainError`` chained ``from`` it,
    including ``validation_error`` and ``revision_conflict`` for constraint violations, so the code alone cannot tell
    these apart from an application's own ``validation_error``; the chain can."""
    if not isinstance(exc, DomainError) or exc.code in _STORAGE_CODES:
        return False
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, sqlite3.Error):
            return False
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return True


def _idle(connection) -> bool:
    """True when no statement of ``connection`` is still active, so the next unit can start on it.

    Since Python 3.11 ``rollback()`` no longer resets cursors, so a cursor that was only partly read and is still
    referenced (a refusal raised inside ``for row in connection.execute(...)``, whose frames the traceback keeps alive)
    leaves its statement open although ``in_transaction`` is already false. On such a connection the next ``BEGIN``
    keeps reading the old snapshot, ``BEGIN IMMEDIATE`` fails as locked, and ``create_function`` is refused. The last is
    the probe: SQLite will not redefine a function while any statement of the connection is active, and every
    ``UnitOfWork`` rebinds this one anyway, so restoring its default (as ``install_sql_functions`` sets it) is harmless."""
    try:
        connection.create_function("inbox_actor", 0, lambda: None)
    except sqlite3.Error:
        return False
    return True


def active_tables(tables=None):
    """The table catalog for a catalog-dependent helper: an explicit mapping, else the running unit's."""
    if tables is not None:
        return tables
    assembly = ACTIVE_ASSEMBLY.get()
    if assembly is None:
        raise DomainError("storage_uninitialized", "Table specifications are only available inside a unit of work")
    return assembly.tables


class UnitOfWork:
    def __init__(self, database, connection, *, writable: bool, project_id=UNSET):
        self.database, self.connection = database, connection
        self.writable, self.project_id = writable, project_id
        self.actor_id = None
        self.completed_file_documents = set()
        # Document lifecycle events waiting for this unit's verified file finalisation.
        self.history_events = {}
        # Memoized derived reads for this unit only. Read units see one
        # snapshot, so a pure derivation cannot change while they are open.
        # Writers must not rely on it: their own changes could make it stale.
        self.memo = {}
        # The armed Task relocation of this unit, if any (see ``relocating``). Never carried to another unit.
        self.relocation = None
        # SQLite holds this callback in C where gc cannot see it: a strong ref would pin
        # this unit and its Database for as long as the pooled connection lives.
        unit = weakref.ref(self)
        connection.create_function("inbox_actor", 0, lambda: getattr(unit(), "actor_id", None))
        connection.create_function("relocation_permits", 3, lambda old, new, task_id: permitted(unit(), old, new, task_id))

    def require_write(self):
        if not self.writable:
            raise DomainError("read_only", "Preparation and reads cannot change operational data")

    def repository(self, table: str, *, project_id=UNSET) -> Repository:
        return Repository(self, table, project_id)

    @contextmanager
    def relocating(self, source, destination, task_ids):
        """Arm the relocation guard for exactly these Task ids and this scope pair, and defer reference checks to commit.

        Only a writable unit can arm it, only once, and it is disarmed (with foreign-key deferral switched off) whether the
        block succeeds or fails. The caller still owns the transaction: a failure inside rolls the whole unit back."""
        self.require_write()
        if self.relocation is not None:
            raise DomainError("relocation_active", "A Task relocation is already in progress in this unit of work")
        guard = RelocationGuard(source, destination, frozenset(task_ids))
        self.relocation = guard
        self.connection.execute("PRAGMA defer_foreign_keys = ON")
        try:
            yield guard
        finally:
            self.relocation = None
            self.connection.execute("PRAGMA defer_foreign_keys = OFF")

    def next_sequence(self, name: str) -> int:
        self.require_write()
        row = self.connection.execute(
            "UPDATE change_sequences SET value = value + 1 WHERE name = ? RETURNING value", (name,)).fetchone()
        if row is None:
            raise ValueError("Unknown change sequence")
        return row[0]


def labelled(database, name):
    """Name this unit's reads, unless an enclosing observation already names them.

    ``Database.observe`` replaces the whole observation, so a labelled read reached from an engine operation would
    drop that operation's name and its request, job and receipt ids -- the ids that say which request a slow unit
    belonged to. Inside one, the enclosing name and ids stay and the unit is attributed to it; anywhere else the
    unit carries the name it was given. The database is whatever object holds ``observe``: the store itself, or a
    stand-in in a test."""
    current = OBSERVATION.get()
    if current[0] != 'unlabelled' or current[1] is not None or current[2] is not None or current[3] is not None:
        return nullcontext()
    return database.observe(name)


@dataclass(frozen=True)
class DatabaseIdentity:
    """A database file as the operating system identifies it: canonical path, device and inode."""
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
        """Whether another file, or none, is under this path now."""
        try:
            return DatabaseIdentity.of(self.path) != self
        except DomainError:
            return True


class Database:
    # anyio's default worker pool plus the background threads that open units
    # (see docs/perf/... Stage 2 report); a bounded LIFO pool this size covers
    # ordinary concurrency without retaining connections nothing will reuse.
    POOL_SIZE = 16

    def __init__(self, path, *, assembly: Assembly, busy_timeout: float = 5.0):
        if str(path) == ":memory:":
            raise ValueError("Use an explicit local file; units of work use separate connections")
        if not isinstance(assembly, Assembly):
            raise TypeError("A Database needs the frozen Assembly built by trusted composition")
        self.path = Path(path).absolute()
        self.assembly = assembly
        if busy_timeout <= 0 or busy_timeout > 60:
            raise ValueError("Busy timeout must be positive and bounded")
        self.busy_timeout = busy_timeout
        self._columns: dict[str, frozenset[str]] = {}
        self._compiled: CompiledTarget | None = None
        self._pool: deque = deque()
        self._pool_lock = threading.Condition()
        self._closed = False
        # The file this process serves, from ``enable_wal`` on. When somebody puts another file in its place, the open
        # connections still work on this one, and no connection is opened to the other: see ``_connect``.
        self.served: DatabaseIdentity | None = None
        # Write units of this process take SQLite's writer in arrival order (see ``WriterQueue``).
        self._writers = WriterQueue()
        # The resolved name of the unit holding this store's writer, with a token that tells this store's own
        # registration from another's: a unit that waited a second or more reports it as ``holder=``. Only a unit
        # opened with ``BEGIN IMMEDIATE`` registers, because only that unit takes the writer at a known moment; a
        # writer in another process and an optimistic unit that takes the writer at its first write are unknown.
        self._holder: tuple[object, str] | None = None

    def _connect(self):
        if self.served is not None and self.served.replaced():
            raise DomainError("storage_error", "The database file was replaced while it was in use")
        connection = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None, check_same_thread=False,
                                     factory=_Connection)
        connection.row_factory = sqlite3.Row
        install_sql_functions(connection)
        connection.execute("PRAGMA foreign_keys = ON")
        # NORMAL, not FULL, on purpose: in WAL mode a commit then no longer waits for the disk (and no longer holds the one
        # writer lock through that wait). After a power cut or an operating-system crash the file stays consistent but the
        # last few commits may be gone; a crash of this process alone loses nothing. Code that must survive a power cut in
        # order (a file effect, an outside send) must not rely on a commit having reached the disk.
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}")
        # Pool-lifetime cache/mmap sizing, set once at connection creation
        # rather than per acquire: these are page-cache tuning, not per-unit
        # transaction state, and there is no reason to reissue them on reuse.
        connection.execute("PRAGMA cache_size = -65536")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            connection.close()
            raise DomainError("storage_configuration", "SQLite foreign keys are unavailable")
        return connection

    def dedicated_connection(self):
        """A fresh connection the caller owns exclusively, outside the pool.

        For a long-lived background reader (the change feed's external-writer
        ticker) that must never be handed to a unit of work and never opens a
        transaction of its own. Callers are responsible for closing it.
        """
        return self._connect()

    def _acquire(self):
        with self._pool_lock:
            if self._pool:
                return self._pool.pop()
        if self.served is not None and self.served.replaced():
            # Only the connections that are open still see the served file; a unit waits its turn for one of them.
            with self._pool_lock:
                if self._pool_lock.wait_for(lambda: self._pool, self.busy_timeout):
                    return self._pool.pop()
        return self._connect()

    def _release(self, connection, *, healthy):
        if healthy:
            try:
                healthy = not connection.in_transaction
            except sqlite3.ProgrammingError:
                healthy = False
        if healthy:
            with self._pool_lock:
                if not self._closed and len(self._pool) < self.POOL_SIZE:
                    self._pool.append(connection)
                    self._pool_lock.notify()
                    return
        connection.close()

    def close(self):
        """Drain the pool. Call from service shutdown and test fixture teardown.

        Idempotent, and safe to call even if units are still in flight: a
        connection currently checked out is simply closed by `_release` (via
        the now-`_closed` pool) instead of being pooled, once its unit ends.
        """
        with self._pool_lock:
            self._closed = True
            pool, self._pool = list(self._pool), deque()
        for connection in pool:
            connection.close()

    def _remember_columns(self, connection):
        self._columns = {table: frozenset(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))
                         for table in self.assembly.tables}

    def compiled(self) -> CompiledTarget:
        """The expected schema inventory, compiled in a disposable in-memory database from the composed DDL.

        Only explicit initialization and validation call this; it never touches a store."""
        if self._compiled is None:
            self._compiled = compile_target(self.assembly)
        return self._compiled

    def initialize_target(self):
        """Create a new, empty store for this composed target. Explicit, for isolated instances and tests.

        Refuses any existing store that already has tables: it never upgrades, converts or re-initializes one.
        The target name, version and digest are recorded so a later ``open_existing`` can prove it is looking
        at exactly this composition, and the created schema is checked against the compiled inventory."""
        target = self.assembly.target
        expected = self.compiled()  # an invalid composition fails before any file or directory exists
        self.path.parent.mkdir(parents=True, exist_ok=True)
        created = not self.path.exists()
        connection = self._connect()
        try:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
                raise DomainError("invalid_database", "Refusing to initialize a store that already has tables")
            if connection.execute("PRAGMA application_id").fetchone()[0] not in (0, APPLICATION_ID):
                raise DomainError("invalid_database", "Database belongs to another application")
            if connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise DomainError("storage_configuration", "SQLite WAL mode is unavailable")
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(IDENTITY_DDL)
            for _owner, statements in self.assembly.schema:
                for statement in statements:
                    connection.execute(statement)
            connection.execute(f'INSERT INTO "{IDENTITY_TABLE}" VALUES (\'target\', ?, ?, ?, ?)',
                               (target.name, target.version, target.digest, utc_now()))
            connection.execute(f"PRAGMA user_version = {target.version}")
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            problems = differences(expected.objects, read_objects(connection))
            if problems:
                raise DomainError("invalid_database", f"Created schema differs from the composition: {describe(problems)}")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise DomainError("invalid_database", "Target schema produced invalid references")
            connection.commit()
            connection.execute("PRAGMA foreign_keys = ON")
            self._remember_columns(connection)
        except sqlite3.Error as exc:
            connection.rollback()
            raise storage_error(exc) from exc
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        if created:
            private_files.set_private(self.path)
        return self

    def columns(self, table: str) -> frozenset[str]:
        if table not in self.assembly.tables:
            raise ValueError("Unknown repository")
        if table not in self._columns:
            raise DomainError("storage_uninitialized", "Initialize the database before use")
        return self._columns[table]

    def _validate_target(self, connection, *, error="invalid_database"):
        """Check an open read-only connection against this composition; raises ``DomainError``.

        The stored identity must be exactly this target, and the schema catalog must hold exactly the compiled
        inventory: the same tables, indexes and triggers, each with its owner table and stored definition. No rows
        are read and nothing is repaired."""
        target = self.assembly.target
        if connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise DomainError(error, "Existing database is not an Operations target store")
        if connection.execute("PRAGMA user_version").fetchone()[0] != target.version:
            raise DomainError("unsupported_schema", "Existing database is not this target schema version; "
                              "no conversion is performed")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if IDENTITY_TABLE not in tables:
            raise DomainError(error, "Existing database has no target identity")
        identity = connection.execute(f'SELECT name, version, digest FROM "{IDENTITY_TABLE}"').fetchall()
        if [tuple(row) for row in identity] != [(target.name, target.version, target.digest)]:
            raise DomainError(error, "Existing database target identity does not match this composition")
        problems = differences(self.compiled().objects, read_objects(connection))
        if problems:
            raise DomainError(error, f"Existing database schema differs from the composed target: {describe(problems)}")
        for validator in self.assembly.validators:
            validator(connection)

    def open_existing(self):
        """Validate an already initialized target store without creating, converting or scanning rows.

        Full integrity/reference checks belong to explicit snapshot validation, not every process start.
        """
        if (not self.path.is_file() or any(path.is_symlink() for path in (self.path, *self.path.parents))):
            raise DomainError("invalid_database", "Existing operational database is missing or crosses a symbolic link")
        connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            install_sql_functions(connection)
            connection.execute("PRAGMA query_only = ON")
            self._validate_target(connection)
            self._remember_columns(connection)
        except sqlite3.Error as exc:
            raise DomainError("invalid_database", "Existing operational schema cannot be read") from exc
        finally:
            connection.close()
        return self

    def enable_wal(self):
        """Prepare a validated store for concurrent runtime readers and writers.

        A standalone backup or offline conversion may use DELETE journaling.
        The host calls this only after taking exclusive instance ownership and
        before admitting work. Inspection through ``open_existing`` stays read-only.
        """
        self.open_existing()
        # Validation may have pooled readers opened in the restored journal
        # mode. Replace those handles before serving; SQLite caches that mode
        # per connection, even when another connection changes the file.
        with self._pool_lock:
            idle, self._pool = list(self._pool), deque()
        for connection in idle:
            connection.close()
        connection = self._connect()
        try:
            if connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise DomainError("storage_configuration", "SQLite WAL mode is unavailable")
        except sqlite3.Error as exc:
            raise DomainError("storage_configuration", "Cannot enable SQLite WAL mode") from exc
        finally:
            connection.close()
        self.served = DatabaseIdentity.of(self.path)
        return self

    def _watch(self, connection):
        """Give this connection the watch triggers of the change feed's watched tables, before a write unit opens.

        Returns None when nothing is watched, True when the connection is set up, and False when it could not be (the unit
        then reports every watched table as changed, which is never too little). The triggers are made again when the
        watched set changed or the file's schema version moved since the connection last made them: a table created later
        (an extension's) gets them, and one dropped and created again (a migration) lost its own with the old table.
        This is outside the unit's transaction on purpose: DDL inside it would be undone by a rollback while the
        connection believed the triggers were there. Read units never come here, and could not (``query_only``)."""
        names = getattr(self.assembly.change_publisher, "watched_tables", None)
        names = names() if names is not None else None
        if not names:
            return None
        try:
            version = connection.execute("PRAGMA main.schema_version").fetchone()[0]
            state = connection.watched
            if state is not None and state[0] is names and state[1] == version:
                return True
            connection.execute(f"CREATE TEMP TABLE IF NOT EXISTS {WATCH_RECORD}(name TEXT PRIMARY KEY) WITHOUT ROWID")
            present = {row[0] for row in connection.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
            wanted = {f"{WATCH_TRIGGER_PREFIX}{name}_{operation.lower()}": (name, operation)
                      for name in names if name in present for operation in WATCH_OPERATIONS}
            found = {row[0] for row in connection.execute(
                "SELECT name FROM temp.sqlite_master WHERE type='trigger' AND name LIKE ?", (WATCH_TRIGGER_PREFIX + "%",))}
            for trigger in found - wanted.keys():
                connection.execute(f'DROP TRIGGER temp."{trigger}"')
            for trigger, (name, operation) in wanted.items():
                if trigger not in found:
                    connection.execute(f'CREATE TEMP TRIGGER "{trigger}" AFTER {operation} ON main."{name}" '
                                       f"BEGIN INSERT OR IGNORE INTO {WATCH_RECORD} VALUES('{name}'); END")
            connection.watched = (names, version)
            return True
        except sqlite3.Error:
            LOGGER.exception("watch_triggers_failed")
            connection.watched = None
            return False

    def _touched(self, connection, watch):
        """The watched tables this write unit changed, read and cleared just before its commit."""
        if watch is False:
            return tuple(self.assembly.change_publisher.watched_tables())
        try:
            names = tuple(row[0] for row in connection.execute(f"SELECT name FROM {WATCH_RECORD}"))
            if names:
                connection.execute(f"DELETE FROM {WATCH_RECORD}")
            return names
        except sqlite3.Error:
            LOGGER.exception("watch_record_failed")
            return tuple(self.assembly.change_publisher.watched_tables())

    @contextmanager
    def _unit(self, *, writable, project_id=UNSET, operation=None, attempt=None):
        """One unit of work. ``attempt`` (see ``write_if_needed``) makes a write unit optimistic: it opens without
        the writer and takes it with its first write, or is abandoned when that write cannot have it at once."""
        if not self._columns:
            raise DomainError("storage_uninitialized", "Initialize the database before use")
        optimistic = attempt is not None
        started, acquired, outcome, healthy = time.monotonic(), None, 'ok', True
        queued, remaining = WriterQueue.REFUSED, None
        helped_by = self._holder[1] if self._holder is not None else None
        holder_token = None
        if writable and not optimistic:
            # Wait for this process's other writers here, in order, instead of polling SQLite for the lock. The
            # wait has the same bound, and giving up is the same failure, as SQLite refusing after its timeout.
            queued = self._writers.enter(self.busy_timeout)
            if not queued:
                self._observe_unit(writable, operation, started, None, time.monotonic(), 'busy', held_by=helped_by)
                raise storage_error(_BUSY)
            if queued == WriterQueue.AFTER_WAITING:
                # What is left of the one busy timeout is all SQLite's own lock may still take (a writer in
                # another process, or a unit of ``write_if_needed`` that is just committing).
                remaining = max(self.busy_timeout - (time.monotonic() - started), .05)
        try:
            connection = self._acquire()
        except BaseException as exc:
            if queued:
                self._writers.leave()
            if isinstance(exc, sqlite3.Error):
                raise storage_error(exc) from exc
            raise
        catalog_token = ACTIVE_ASSEMBLY.set(self.assembly)
        memo_token = UNIT_MEMO.set({})
        handle = None
        try:
            # A pooled connection may have last been used by a unit that set
            # this the other way; a fresh connection defaults to OFF, but that
            # must not be relied on now that connections outlive one unit.
            connection.execute("PRAGMA query_only = OFF" if writable else "PRAGMA query_only = ON")
            watch = self._watch(connection) if writable else None
            if remaining is None:
                connection.execute("BEGIN IMMEDIATE" if writable and not optimistic else "BEGIN")
            else:
                connection.execute(f"PRAGMA busy_timeout = {int(remaining * 1000)}")
                try:
                    connection.execute("BEGIN IMMEDIATE")
                finally:
                    connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}")
            acquired = time.monotonic()
            if writable and not optimistic:
                # This unit has the writer from here to its release; a later unit that waits can name it.
                holder_token = self._claim_writer(operation)
            # A coarse-tagged unit (the routine scheduler tick, job admission) opens
            # this on a fixed cadence whether or not there is anything to do; only a
            # real row change means the coarse kind actually moved (change_feed.py's
            # `_publish_commit`). Compared, never assumed: `total_changes` is
            # cumulative over the pooled connection's whole lifetime, so only the
            # delta across this one unit means anything.
            changes_before = connection.total_changes if writable else None
            # Everything an optimistic unit runs, the commit hooks below included, goes through the handle that
            # notices a refused write; an ordinary unit uses the connection itself.
            # An optimistic unit takes the writer at its first write, so it can only name itself from then on: the
            # claim below runs at that moment, not at the open.
            handle = (_OptimisticConnection(connection, attempt,
                                            claim=(lambda: self._claim_writer(operation)) if writable else None)
                      if optimistic else connection)
            uow = UnitOfWork(self, handle, writable=writable, project_id=project_id)
            yield uow
            publisher, captured, touched = self.assembly.change_publisher, None, ()
            if writable:
                # Same-transaction half: the publisher's capture, then each contributed finalizer in registration
                # order. A failure here propagates and rolls the whole unit back.
                if publisher is not None:
                    captured = publisher.capture(handle)
                for finalizer in self.assembly.finalizers:
                    finalizer(uow)
            if optimistic and attempt.refused:
                # Something in the body swallowed the refusal and carried on. Nothing of this attempt is kept.
                raise _WriterRequired()
            if watch is not None and connection.total_changes != changes_before:
                # After the finalizers, which may write watched tables too; a unit that changed no row fired no trigger.
                touched = self._touched(connection, watch)
            connection.commit()
            if writable and publisher is not None:
                # Post-commit half: the unit is durable, so a notification failure can neither undo nor fail it.
                name, _, _, _ = OBSERVATION.get()
                try:
                    publisher.publish_commit(captured=captured, operation=operation or name,
                        project_id=None if project_id is UNSET else project_id,
                        wrote=connection.total_changes != changes_before,
                        **({"touched_tables": touched} if touched else {}))
                except Exception:
                    LOGGER.exception("change_publish_failed operation=%s", operation or name)
        except sqlite3.Error as exc:
            outcome = storage_error(exc).code
            healthy = False
            connection.rollback()
            raise storage_error(exc) from exc
        except BaseException as exc:
            abandoned = optimistic and (attempt.refused or isinstance(exc, _WriterRequired))
            outcome = 'writer_required' if abandoned else 'rolled_back'
            healthy = False
            connection.rollback()
            # Once rolled back, the connection is as sound as after a commit when the body ended in a refusal the
            # operation chose to make (``is_application_refusal``) or in an abandoned optimistic attempt, which only
            # read: a unit sets nothing on its connection that outlives its transaction (``query_only`` and the
            # busy timeout are set again by every unit, the SQL functions are rebound by each ``UnitOfWork``, the
            # unit memo and the deferred foreign-key check end with the transaction), and ``_release`` still
            # refuses a connection left in a transaction and ``_idle`` one that still has a statement open (a cursor
            # the body left half read survives the rollback). No other failure vouches for the state it leaves behind:
            # a storage failure, an unexpected exception, or a cancellation may have stopped anywhere.
            healthy = (abandoned or is_application_refusal(exc)) and _idle(connection)
            raise
        finally:
            ACTIVE_ASSEMBLY.reset(catalog_token)
            UNIT_MEMO.reset(memo_token)
            if handle is not None and optimistic and not attempt.refused:
                try:
                    handle.settle()  # a write whose rows were read back last is only counted by now
                except sqlite3.Error:
                    pass
            self._release(connection, healthy=healthy)
            claimed = holder_token if not optimistic else getattr(handle, "holder_token", None)
            if claimed is not None and self._holder is not None and self._holder[0] is claimed:
                self._holder = None
            if queued:
                self._writers.leave()
            ended = time.monotonic()
            if optimistic:
                # It held the writer only from its first write; one that never wrote was a read unit in effect.
                wrote_at = attempt.wrote_at
                self._observe_unit(wrote_at is not None, operation, started, acquired, ended, outcome,
                                   blocking=0 if wrote_at is None else ended - wrote_at, held_by=helped_by)
            else:
                self._observe_unit(writable, operation, started, acquired, ended, outcome, held_by=helped_by)

    def _observe_unit(self, writable, operation, started, acquired, ended, outcome, *, blocking=None, held_by=None):
        """Request timing and the slow-unit warning for one finished unit.

        ``wait`` is the time to open the transaction: for a writer, its place in this process's queue and then the
        lock. ``blocking`` is how long the unit kept the writer from others when that is not its whole hold time
        (an optimistic unit, from its first write); the warning reports that figure. An attempt abandoned for the
        writer is timed but not warned about: the unit that repeats it is the one that waits and holds."""
        wait = (ended if acquired is None else acquired) - started
        held = ended - acquired if acquired is not None else 0
        timing = REQUEST_TIMING.get()
        if timing is not None:
            timing.record(writable=writable, wait=wait, held=held)
        if outcome == 'writer_required':
            return
        if blocking is None:
            blocking = held
        if wait >= .25 or blocking >= .25 or outcome == 'busy':
            name, request_id, job_id, receipt_id = OBSERVATION.get()
            resolved_operation = operation or name
            # Reuse `ended`, already sampled above, instead of a fresh
            # `time.monotonic()` call, so the throttle adds no new clock
            # read for callers (and test fake-clock iterators) to account for.
            last_warned = _SLOW_UNIT_LAST_WARNED_AT.get(resolved_operation)
            if last_warned is None or ended - last_warned >= _SLOW_UNIT_WARNING_WINDOW_SECONDS:
                _SLOW_UNIT_LAST_WARNED_AT[resolved_operation] = ended
                # A wait of a second or more names what held the writer when this unit started waiting. Only this
                # process's writers are visible, so another process's unit is unknown here.
                waited_for = f" holder={held_by or 'unknown'}" if wait >= 1.0 else ''
                LOGGER.warning('storage_transaction operation=%s request_id=%s job_id=%s receipt_id=%s wait_ms=%.1f hold_ms=%.1f outcome=%s%s',
                    resolved_operation, request_id, job_id, receipt_id, wait * 1000, blocking * 1000, outcome, waited_for)

    def _claim_writer(self, operation):
        """Register this store's writer for the unit that just took it; return the token only that unit clears."""
        token = object()
        self._holder = (token, operation or OBSERVATION.get()[0])
        return token

    @contextmanager
    def observe(self, operation, request_id=None, *, job_id=None, receipt_id=None):
        # Never log SQL, arguments, credentials or exception text.
        name = operation if isinstance(operation, str) and re.fullmatch(r'[a-z_.]{1,100}', operation) else 'unknown'
        def identity(value):
            return value if isinstance(value, str) and re.fullmatch(r'[0-9a-f-]{36}', value) else None
        token = OBSERVATION.set((name, identity(request_id), identity(job_id), identity(receipt_id)))
        try:
            yield
        finally:
            OBSERVATION.reset(token)

    def read(self, *, project_id=UNSET):
        return self._unit(writable=False, project_id=project_id)

    def transaction(self, *, project_id=UNSET, operation=None):
        return self._unit(writable=True, project_id=project_id, operation=operation)

    def write_if_needed(self, body, *, project_id=UNSET, operation=None):
        """Run ``body(uow)`` as one write unit and return its result, holding the writer only if it writes.

        For work that runs often and usually finds nothing to change: a periodic reconcile, a claim that is rarely
        due. Such a unit used to take the writer first and decide afterwards, so every other writer queued behind
        its reads and its Python. Here it opens without the writer and SQLite takes it with the first write
        statement. Until then the unit reads one snapshot, and SQLite grants the writer only if nothing has been
        committed since that snapshot, so what was read is still exactly what a unit holding the writer from the
        start would have read. A unit that never writes commits nothing and never holds the writer at all.

        When the first write cannot have the writer at once (another unit is writing, or one committed in the
        meantime), the attempt is rolled back and ``body`` runs again inside an ordinary write unit, which waits
        its turn like every other. So ``body`` may run twice and must be safe to repeat: everything it does before
        its first write has to be something a second run can simply do again. Its database work is, by the
        rollback. A statement that changes no row still takes the writer, so a body that should stay out of other
        writers' way checks first and writes only a real difference.

        The unit is a write unit throughout: ``uow.writable`` is true, the commit hooks run, and the caller keeps
        whatever write admission it holds around this call."""
        attempt = _Attempt()
        try:
            with self._unit(writable=True, project_id=project_id, operation=operation, attempt=attempt) as uow:
                return body(uow)
        except _WriterRequired:
            pass
        except Exception:
            # An error raised after a refused write describes the abandoned attempt, not the work.
            if not attempt.refused:
                raise
        with self._unit(writable=True, project_id=project_id, operation=operation) as uow:
            return body(uow)

    def validate_snapshot(self, path):
        """Check a copied store against this composition's target identity, integrity and references."""
        path = Path(path).resolve(strict=True)
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            install_sql_functions(connection)
            try:
                self._validate_target(connection, error="invalid_backup")
            except DomainError as exc:
                if exc.code == "unsupported_schema":
                    raise DomainError("unsupported_schema", "Snapshot schema is unsupported") from exc
                raise
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise DomainError("invalid_backup", "Snapshot failed integrity validation")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise DomainError("invalid_backup", "Snapshot contains invalid references")
            counts = {table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                      for table in self.assembly.tables}
            return {"schema_version": self.assembly.target.version, "record_counts": counts}
        except sqlite3.Error as exc:
            raise DomainError("invalid_backup", "Snapshot cannot be read") from exc
        finally:
            connection.close()

    def _publish_snapshot(self, source, destination, *, timeout=60.0):
        destination = Path(destination).absolute()
        private_files.make_private_folders(destination.parent)
        if destination.exists():
            raise DomainError("backup_exists", "Snapshot destination already exists")
        fd, name = private_files.make_temporary_file(destination.parent, prefix=".snapshot-", suffix=".sqlite3")
        os.close(fd)
        temporary = Path(name)
        target = sqlite3.connect(temporary)
        started = time.monotonic()

        def progress(_status, _remaining, _total):
            if time.monotonic() - started > timeout:
                raise DomainError("busy", "Snapshot exceeded its bounded deadline", retryable=True)

        try:
            source.backup(target, pages=128, progress=progress, sleep=0.05)
            target.close()
            metadata = self.validate_snapshot(temporary)
            with temporary.open("rb+") as handle:      # Windows flushes a file through a writable handle, not a read-only one
                os.fsync(handle.fileno())
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            private_files.link_entry(temporary.parent, temporary.name, destination.name, follow_symlinks=True)
            private_files.sync_folder(destination.parent)
            return {"path": str(destination), "checksum": digest, **metadata}
        except FileExistsError as exc:
            raise DomainError("backup_exists", "Snapshot destination already exists") from exc
        finally:
            target.close()
            temporary.unlink(missing_ok=True)

    def backup(self, destination, *, timeout=60.0):
        if not self._columns:
            raise DomainError("storage_uninitialized", "Initialize the database before use")
        connection = self._connect()
        try:
            return self._publish_snapshot(connection, destination, timeout=timeout)
        except sqlite3.Error as exc:
            raise storage_error(exc) from exc
        finally:
            connection.close()

    def restore(self, snapshot, destination, *, expected_checksum=None):
        """Publish a validated snapshot at a new path and return a Database for it (opened and validated)."""
        snapshot = Path(snapshot).resolve(strict=True)
        self.validate_snapshot(snapshot)
        if expected_checksum is not None:
            with snapshot.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != expected_checksum:
                    raise DomainError("invalid_backup", "Snapshot checksum does not match")
        source = sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)
        try:
            self._publish_snapshot(source, destination)
        finally:
            source.close()
        return Database(destination, assembly=self.assembly, busy_timeout=self.busy_timeout).open_existing()
