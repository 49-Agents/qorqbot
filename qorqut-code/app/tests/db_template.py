"""A per-process template of an initialized store, so a test copies the schema instead of building it.

``Database.initialize_target`` compiles the composed target in a disposable in-memory database, executes its
DDL, checks the created schema against that inventory and records the target identity: about a quarter of a
second per store, paid again by every test that wants a fresh one. This module builds one template store per
composed target per process — keyed by the ``SchemaTarget`` digest, which already covers owners, DDL, table
specs and immutable columns, together with the engine constants the store is checked against — and hands each
test a copy at its own path through the SQLite backup API, which preserves the template's WAL journal mode,
``user_version``, ``application_id`` and identity row byte for byte. Everything ``initialize_target`` does
beyond executing DDL is reproduced on the copy: the private file mode of a newly created store, and the column
inventory a ``Database`` remembers for its repositories.

A store that already exists at the target path, and any composition whose template cannot be built, is left to
``Database.initialize_target`` itself, so its exact refusals and errors still happen at the test's own path.
``QORQUT_TEST_NO_DB_TEMPLATE=1`` in the environment makes every store build directly, for comparing results
and timing with and without the template.
"""
import atexit
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading

from qorqut_system import private_files
from qorqut_operations.storage.database import APPLICATION_ID, Database
from qorqut_operations.storage.inventory import IDENTITY_DDL

SWITCH = "QORQUT_TEST_NO_DB_TEMPLATE"
_LOCK = threading.Lock()
_TEMPLATES: dict[str, Path] = {}
_ROOT: Path | None = None


def enabled() -> bool:
    """Whether the template is in use; ``QORQUT_TEST_NO_DB_TEMPLATE=1`` turns it off for this process."""
    return os.environ.get(SWITCH) != "1"


def template_key(database: Database) -> str:
    """The identity of the store ``database`` would initialize: its target's digest plus the engine constants.

    The digest of a ``SchemaTarget`` covers the owners' DDL, the table specifications and the immutable
    columns, so two compositions with the same digest hold the same schema; the application id and the
    identity table's DDL are constants of the engine rather than the composition, and a change to either
    changes the store's content without changing the digest."""
    target = database.assembly.target
    identity = f"{target.name}/{target.version}/{target.digest}/{APPLICATION_ID}/{IDENTITY_DDL}"
    return hashlib.sha256(identity.encode()).hexdigest()


def _scratch() -> str | None:
    """Where template files live: the directory SQLite's temporary files already use, else the system default."""
    for candidate in (os.environ.get("SQLITE_TMPDIR"), "/dev/shm"):
        if candidate and Path(candidate).is_dir():
            return candidate
    return None


def _template(database: Database) -> Path:
    """The per-process template store for ``database``'s assembly, built by ``initialize_target`` on first use."""
    key = template_key(database)
    with _LOCK:
        path = _TEMPLATES.get(key)
        if path is not None and path.is_file():
            return path
        global _ROOT
        if _ROOT is None:
            _ROOT = Path(tempfile.mkdtemp(prefix="qorqut-db-template-", dir=_scratch()))
            atexit.register(shutil.rmtree, _ROOT, True)
        path = _ROOT / f"{key}.sqlite3"
        Database(path, assembly=database.assembly).initialize_target().close()
        _TEMPLATES[key] = path
        return path


def initialize_target(database: Database) -> Database:
    """Initialize ``database``'s store: a copy of the per-process template, built directly only when disabled.

    Call this where a fixture called ``database.initialize_target()``. A store that already exists at the
    database's path is never overwritten with a copy: ``initialize_target`` itself runs, so a store with tables
    is refused exactly as before. A composition whose template cannot be built fails with the same error
    ``initialize_target`` raises, before any file exists at the test's own path."""
    if not enabled() or database.path.exists():
        return database.initialize_target()
    template = _template(database)
    database.path.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(template.as_uri() + "?mode=ro", uri=True)
    try:
        destination = sqlite3.connect(database.path)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    private_files.set_private(database.path)
    connection = sqlite3.connect(database.path)
    try:
        database._remember_columns(connection)
    finally:
        connection.close()
    return database
