from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import weakref
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

from qorqut_system import locks, private_files, processes
from qorqut_system.errors import PrivateFileError

from .errors import AgenticError, StoreError
from .util import ensure

SCHEMA_VERSION = 3
DB_NAME = "state.sqlite3"
LOCK_NAME = "authoring.lock"
UNFINISHED_PUBLICATION = "stage NOT IN ('prepared','merged','complete','superseded')"

# sqlite_master is compared with this text, white space included.
DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    source_refs TEXT NOT NULL,
    trust TEXT NOT NULL,
    package_ids TEXT NOT NULL,
    entry_refs TEXT NOT NULL,
    details TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_files (
    change_id TEXT NOT NULL REFERENCES changes(change_id),
    ordinal INTEGER NOT NULL,
    path TEXT NOT NULL,
    action TEXT NOT NULL,
    before_sha256 TEXT,
    after_sha256 TEXT,
    commit_id TEXT,
    PRIMARY KEY (change_id, ordinal)
);
CREATE INDEX IF NOT EXISTS change_files_path ON change_files(path);

CREATE TABLE IF NOT EXISTS inventory (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_changes (
    change_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    attribution TEXT NOT NULL,
    package_ids TEXT NOT NULL,
    entry_refs TEXT NOT NULL,
    details TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_files (
    change_id TEXT NOT NULL REFERENCES pending_changes(change_id),
    ordinal INTEGER NOT NULL,
    path TEXT NOT NULL,
    action TEXT NOT NULL,
    before_sha256 TEXT,
    after_sha256 TEXT,
    before_content BLOB,
    after_content BLOB,
    mode INTEGER,
    PRIMARY KEY (change_id, ordinal)
);

CREATE TABLE IF NOT EXISTS consumers (
    name TEXT PRIMARY KEY,
    cursor INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invocations (
    invocation_id TEXT PRIMARY KEY,
    tool_ref TEXT NOT NULL,
    purpose TEXT NOT NULL,
    actor TEXT,
    request_sha256 TEXT NOT NULL,
    definition_revision TEXT NOT NULL,
    code_revision TEXT NOT NULL,
    status TEXT NOT NULL,
    failure_code TEXT,
    effect_state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    runner TEXT,
    exit_code INTEGER,
    output TEXT,
    diagnostics TEXT,
    limits TEXT NOT NULL,
    reconciliation TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    workflow_ref TEXT NOT NULL,
    workflow_revision TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    control TEXT NOT NULL,
    completed_at TEXT,
    cancelled_at TEXT,
    selection TEXT NOT NULL,
    snapshot TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_arguments (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    note TEXT,
    confirmed INTEGER NOT NULL,
    supplied_by TEXT,
    at TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE IF NOT EXISTS run_steps (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    step_id TEXT NOT NULL,
    state TEXT NOT NULL,
    verification TEXT NOT NULL,
    started_at TEXT,
    started_by TEXT,
    completed_at TEXT,
    completed_by TEXT,
    completion_note TEXT,
    output TEXT,
    PRIMARY KEY (run_id, step_id)
);

CREATE TABLE IF NOT EXISTS run_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    step_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT,
    output TEXT,
    status TEXT NOT NULL,
    feedback TEXT,
    invocation_id TEXT,
    block_reason TEXT,
    details TEXT,
    UNIQUE (run_id, operation_id)
);

CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    ordinal INTEGER NOT NULL,
    at TEXT NOT NULL,
    type TEXT NOT NULL,
    actor TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (run_id, ordinal)
);

CREATE TABLE IF NOT EXISTS workflow_ops (
    scope TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, operation_id)
);
"""

_held: list[SimpleNamespace] = []  # the authoring locks of this process, one for each owning thread and file
_mutex = threading.Lock()
_generation = 0
_inherited: list[sqlite3.Connection | None] = []
_stores: weakref.WeakSet[Store] = weakref.WeakSet()  # of this process; read and changed under ``_mutex``


def authoring_generation() -> int:
    """Moves when this process has released an exclusive authoring lock, under which every edit is made, unless all who
    held it found nothing changed."""
    return _generation


def _forget_locks():
    # Only closed: unlocking in the child would release the parent's lock.
    global _mutex
    for held in _held:
        try:
            held.lock.close()
        except OSError:
            pass
    _held.clear()
    _mutex = threading.Lock()


processes.register_after_fork(_forget_locks)


def _install(conn, version):
    """Add the tables of ``version`` in the caller's transaction, which executescript would commit."""
    from .overseer import schema
    for statement in {1: DDL, 2: schema.DDL, 3: schema.OUTSIDE_DDL}[version].split(";"):
        if statement.strip():
            conn.execute(statement)


def _verify_layout(conn, version):
    query = "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    with closing(sqlite3.connect(":memory:")) as expected:
        for step in range(1, int(version) + 1):
            _install(expected, step)
        ensure([tuple(row) for row in conn.execute(query)] == expected.execute(query).fetchall(),
               "unknown or partial state schema", StoreError, code="state_mismatch")


def _meta(conn):
    return {key: value for key, value in conn.execute("SELECT key, value FROM meta")}


def _refuse_pending(conn):
    ensure(not any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                   for table in ("pending_changes", "pending_files")),
           "unfinished authoring requires recovery", StoreError, code="state_mismatch")


def _upgrade(conn, version, completed_at):
    _install(conn, version)
    conn.execute("INSERT INTO overseer_migrations VALUES (?, ?, ?)", (version - 1, version, completed_at))
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),))


def _migrated(conn, version):
    row = conn.execute("SELECT completed_at FROM overseer_migrations WHERE from_version = ? AND to_version = ?",
                       (version - 1, version)).fetchone()
    ensure(row, f"state was not migrated from schema {version - 1}", StoreError, code="state_mismatch")
    return {"from_version": version - 1, "to_version": version, "completed_at": row[0], "replayed": True}


class Store:
    def __init__(self, state_dir: Path | str):
        self.state_dir = Path(state_dir)
        self.db_path = self.state_dir / DB_NAME
        self.lock_path = self.state_dir / LOCK_NAME
        self.scratch_dir = self.state_dir / "scratch"
        self._watch = SimpleNamespace(pid=os.getpid(), serial=0, conn=None, mutex=threading.Lock())
        with _mutex:
            _stores.add(self)

    def _open(self, mode, timeout, **options):
        return sqlite3.connect(f"{self.db_path.absolute().as_uri()}?mode={mode}", uri=True, timeout=timeout,
                               isolation_level=None, **options)

    def data_version(self) -> tuple[int, int] | None:
        """``(connection serial, data_version)``, which moves when another connection commits; ``None`` means changed.

        SQLite's number compares only on one connection, so one is kept for it."""
        watch = self._watch
        if watch.pid != os.getpid():
            # The parent's connection may be neither used nor closed here, so it is only kept alive.
            _inherited.append(watch.conn)
            watch = self._watch = SimpleNamespace(pid=os.getpid(), serial=watch.serial + 1, conn=None,
                                                  mutex=threading.Lock())
        with watch.mutex:
            try:
                if watch.conn is None:
                    watch.serial += 1
                    watch.conn = self._open("ro", 1.0, check_same_thread=False)
                return watch.serial, int(watch.conn.execute("PRAGMA data_version").fetchone()[0])
            except (sqlite3.Error, TypeError, ValueError):
                failed, watch.conn = watch.conn, None
                try:
                    if failed is not None:
                        failed.close()
                except sqlite3.Error:
                    pass
                return None

    def connect(self, *, readonly: bool = False, create: bool = False) -> sqlite3.Connection:
        try:
            conn = self._open("rwc" if create else "ro" if readonly else "rw", 30.0)
        except sqlite3.OperationalError as exc:
            raise StoreError("cannot open the existing runtime database", details={"state": str(self.state_dir)}) from exc
        conn.row_factory = sqlite3.Row
        for setting in ("busy_timeout = 30000", "foreign_keys = ON", "synchronous = FULL"):
            conn.execute("PRAGMA " + setting)
        return conn

    @contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        with closing(self.connect(readonly=True)) as conn:
            yield conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            if conn.total_changes:
                # The writer is then the last of this process to close, which empties the write-ahead log: an offline update
                # refuses a database that still has one. Every marker moves for the write anyway.
                with _mutex:
                    stores = [store for store in _stores if store.db_path == self.db_path]
                for store in stores:
                    store._stop_watching()

    def _stop_watching(self):
        watch = self._watch
        if watch.pid == os.getpid():
            with watch.mutex:
                conn, watch.conn = watch.conn, None
                if conn is not None:
                    conn.close()

    def exists(self) -> bool:
        if not self.db_path.is_file():
            return False
        with self.reader() as conn:
            try:
                return "initialized_at" in _meta(conn)
            except sqlite3.DatabaseError:
                return False

    def create(self, root_path: str, initialized_at: str, instance_id: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        private_files.set_private(self.state_dir, mode=0o700)
        self.scratch_dir.mkdir(exist_ok=True)
        with closing(self.connect(create=True)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            for version in range(1, SCHEMA_VERSION + 1):
                _install(conn, version)
            conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", [
                ("schema_version", str(SCHEMA_VERSION)), ("root_path", root_path), ("instance_id", instance_id),
                ("initialized_at", initialized_at)])
            conn.execute("COMMIT")
        self.lock_path.touch(mode=0o600, exist_ok=True)

    def verify(self, root_path: str, *, rebind_root: bool = False) -> dict[str, str]:
        ensure(self.exists(), f"no initialized agentic state at {self.state_dir}; open never creates one", StoreError,
               state=str(self.state_dir))
        with self.reader() as conn:
            meta = _meta(conn)
            found = meta.get("schema_version")
            if found == str(SCHEMA_VERSION):
                _verify_layout(conn, found)
        ensure(found == str(SCHEMA_VERSION), f"unsupported state schema version {found!r}", StoreError,
               code="migration_required" if found in ("1", "2") else "state_mismatch",
               found=found, supported=SCHEMA_VERSION)
        if meta.get("root_path") != root_path:
            ensure(rebind_root, "the state store is bound to a different authoring root; pass rebind_root=True to move it",
                   StoreError, code="state_mismatch", bound_root=meta.get("root_path"), given_root=root_path)
            with self.transaction() as conn:
                conn.execute("UPDATE meta SET value = ? WHERE key = 'root_path'", (root_path,))
            meta["root_path"] = root_path
        return meta

    @contextmanager
    def _migrating(self):
        ensure(self.exists(), "no initialized agentic state", StoreError)
        with self.lock(exclusive=True), self.transaction() as conn:
            yield conn

    def migrate_to_current(self, root_path: str, completed_at: str) -> dict[str, object]:
        with self._migrating() as conn:
            return self._migrate_to_current(conn, root_path, completed_at)

    def _migrate_to_current(self, conn, root_path: str, completed_at: str) -> dict[str, object]:
        """Works in the caller's transaction."""
        try:
            meta = _meta(conn)
            version = meta.get("schema_version")
            ensure(version in ("1", "2", "3") and meta.get("root_path") == root_path and meta.get("initialized_at")
                   and re.fullmatch("inst_[0-9a-f]{32}", meta.get("instance_id", "")),
                   "unknown or invalid state metadata", StoreError, code="state_mismatch")
            _verify_layout(conn, version)
            _refuse_pending(conn)
            ensure(version == "1" or not conn.execute(
                f"SELECT 1 FROM overseer_publications WHERE {UNFINISHED_PUBLICATION} LIMIT 1").fetchone(),
                "unfinished publication requires recovery", StoreError, code="state_mismatch")
            if version == "3":
                return _migrated(conn, 3)
            for target in range(int(version) + 1, SCHEMA_VERSION + 1):
                _upgrade(conn, target, completed_at)
            return {"from_version": int(version), "to_version": SCHEMA_VERSION, "completed_at": completed_at,
                    "replayed": False}
        except sqlite3.DatabaseError as exc:
            raise StoreError("unknown or partial state schema", code="state_mismatch") from exc

    @contextmanager
    def lock(self, *, exclusive: bool, timeout: float = 30.0) -> Iterator[SimpleNamespace]:
        """Its thread may take it again. ``timeout`` is in seconds.

        Yields ``exclusive``, how the thread holds it by now, and ``unchanged``, which a holder that found nothing changed
        sets as its last step: the release then leaves ``authoring_generation`` as it is."""
        global _generation
        try:
            lock = locks.open_lock(self.lock_path.parent, self.lock_path.name, create=False, write=False, regular=True,
                                   verify=True)
        except (OSError, PrivateFileError) as exc:
            raise StoreError("the initialized authoring lock is missing or unusable; open does not repair state",
                             details={"path": str(self.lock_path)}) from exc
        with closing(lock):
            held = SimpleNamespace(lock=lock, exclusive=exclusive, identity=tuple(lock.identity),
                                   path=os.path.abspath(self.lock_path), owner=(os.getpid(), threading.get_ident()),
                                   unchanged=False, changed=False)
            with _mutex:
                mine = [other for other in _held if other.owner == held.owner]
            outer = next((other for other in mine if other.identity == held.identity), None)
            if outer:
                ensure(outer.exclusive or not exclusive, "shared authoring lock cannot be upgraded", AgenticError,
                       code="state_conflict")
                inner = SimpleNamespace(exclusive=outer.exclusive, unchanged=False)
                try:
                    yield inner
                finally:
                    outer.changed |= exclusive and not inner.unchanged
                return
            ensure(all(other.path != held.path for other in mine), "the authoring lock identity changed while held",
                   StoreError, code="state_mismatch")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    lock.acquire(exclusive=exclusive, wait=False)
                    break
                except BlockingIOError:
                    ensure(time.monotonic() < deadline, "could not acquire the authoring lock in time", AgenticError,
                           code="lock_timeout", timeout_seconds=timeout)
                    time.sleep(0.01)
            try:
                lock.verify()
            except PrivateFileError as exc:
                raise StoreError("the authoring lock identity changed during acquisition", code="state_mismatch") from exc
            with _mutex:
                _held.append(held)
            try:
                yield held
            finally:
                with _mutex:
                    _held[:] = [other for other in _held if other is not held]
                    # Before the unlock, so that whoever reads after the release sees it moved.
                    _generation += exclusive and (held.changed or not held.unchanged)
                lock.release()
