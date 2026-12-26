"""Explicit offline Operations schema transition ``v1.3-agentic-overseer-1``.

The host composition has two additive storage owners the deployed v1.3/1073 store never had: ``agentic-inbox`` (the
transport cursor of the module change feed) and ``overseer`` (the bridge's private associations, signoffs and scheduled
occurrence records). Opening either composition requires the stored target identity, so the old store is refused and
this module is the one explicit, offline way to add exactly those two contributions. Nothing calls it on startup, on a
read, from chat or from a schedule, and ordinary ``Database.open_existing``, the service start and the fresh-instance
initializer keep their strict semantics.

The transition is compiled from the same trusted ``HostComposition`` the host opens: the predecessor is the current
contributions without the two named ``StorageContribution`` owners, the target is the full composition, with the same
explicitly selected extensions on both sides. Preparation proves that the target schema is a purely additive extension
of the predecessor schema (no removed or changed object, no blanket script) and freezes the transition id, the
canonical instance, the selected extension ids, both target identities, the added object names and one canonical plan
digest. Inspection and preparation are read-only (SQLite ``mode=ro``/``query_only``; a fully checkpointed store is
opened ``immutable`` so it creates no file, directory, binding or lock either). A store left with a complete
``-wal``/``-shm`` pair from an unclean stop is read through an ordinary read-only snapshot that includes the pending WAL
content and creates no missing artifact; an incomplete pair is refused before any connection exists, because this module
never checkpoints, copies, repairs or ignores WAL content, and a state is recognised only with the Operations
``application_id`` and target ``user_version`` as well as the identity and schema.

Apply takes the saved plan, owns the instance lifetime lock (or verifies the caller's already-held one for a
coordinated offline release), rechecks the plan and the exact actual predecessor, publishes a verified private SQLite
backup (SQLite's backup API, 0600 inside an owned 0700 directory, never replaced), then runs the two contributions'
individual trusted DDL statements and the one identity-digest update in a single ``BEGIN IMMEDIATE`` transaction. Any
exception before ``COMMIT`` rolls back every DDL and identity effect; a failed or interrupted attempt is reported,
never inferred or repaired. A retry against an exact target store is a validated no-op: no DDL, no second backup. The
predecessor is never rewritten, no row content is copied, and no agentic tree, profile, permission or runtime service
is touched.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import time

from qorqut_operations.contracts import DomainError, canonical_hash
from qorqut_operations.storage.assembly import Assembly, AssemblyError, StorageContribution
from qorqut_operations.storage.database import APPLICATION_ID, Database
from qorqut_operations.storage.inventory import (IDENTITY_TABLE, CompiledTarget, compile_target, describe, differences,
                                                 read_objects)
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.composition.assembly import HostComposition, host_assembly, host_contributions
from qorqut.composition import extension_tables
from qorqut.composition.extension_tables import recorded
from qorqut.extensions import NO_EXTENSIONS, ExtensionSet
from qorqut.instance_paths import InstancePathError, InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.service.ownership import LOCK_NAME, InstanceOwnership
from qorqut.private_files import fsync_directory, read_private_file, require_private_directory, write_private_file
from qorqut_system import private_files

TRANSITION_ID = "v1.3-agentic-overseer-1"
PLAN_FORMAT = 1
# The predecessor composition is the host's without these storage owners.
EXCLUDED_OWNERS = ("agentic-inbox", "overseer")
PLAN_KEYS = frozenset({"format", "transition", "instance_root", "database", "selected_extensions", "predecessor",
                       "target", "additions", "plan_digest"})
MAX_PLAN_BYTES = 64 * 1024
BACKUP_PREFIX = ".agentic-overseer-backup-"
BACKUP_DEADLINE_SECONDS = 60.0
BUSY_TIMEOUT_SECONDS = 60.0
SQLITE_TYPES = ("table", "index", "trigger")
COPY_STEP = "copy"
_BACKUP_EXISTS = "The backup destination already exists; a backup is never replaced"


@dataclass(frozen=True)
class _Transition:
    extensions: ExtensionSet
    predecessor: Assembly
    target: Assembly
    contributions: tuple[StorageContribution, ...]
    additions: dict
    predecessor_objects: CompiledTarget
    target_objects: CompiledTarget
    name: str = TRANSITION_ID


def _identity(assembly: Assembly) -> dict:
    return {"name": assembly.target.name, "version": assembly.target.version, "digest": assembly.target.digest}


def _named(keys):
    return [f"{kind} {name}" for kind, name in keys]


def _additions(before: CompiledTarget, after: CompiledTarget, changed=frozenset()) -> dict:
    """``changed`` holds the ``(kind, name)`` of objects that may be rewritten."""
    old, new = before.objects, after.objects
    removed = sorted(old.keys() - new.keys())
    rewritten = sorted(key for key in old.keys() & new.keys() if old[key] != new[key])
    unexpected = [key for key in rewritten if key not in set(changed)]
    if removed or unexpected:
        raise DomainError("invalid_installation", "The selected host composition is not an additive extension of the "
                          "predecessor schema, nor the rewrite its transition declares; this transition never drops or "
                          "alters a predecessor object it did not name",
                          details={"removed": _named(removed)[:8], "changed": _named(unexpected)[:8]})
    added = sorted(new.keys() - old.keys())
    unsupported = sorted({kind for kind, _name in added} - set(SQLITE_TYPES))
    if unsupported:
        raise DomainError("invalid_installation", "The selected host composition adds an unsupported schema object type",
                          details={"types": unsupported})
    additions = {group: [name for kind, name in added if kind == wanted]
                 for group, wanted in zip(("tables", "indexes", "triggers"), SQLITE_TYPES)}
    if rewritten:
        additions["changed"] = _named(rewritten)
    return additions


def _require_creates(contributions, message):
    if any(not statement.lstrip().upper().startswith("CREATE ")
           for contribution in contributions for statement in contribution.schema):
        raise DomainError("invalid_installation", message)


def _compile(extensions, predecessor, target, contributions, name=TRANSITION_ID) -> _Transition:
    before, after = compile_target(predecessor), compile_target(target)
    return _Transition(extensions, predecessor, target, contributions, _additions(before, after), before, after, name)


def _transition_for(extensions=NO_EXTENSIONS, *, tables) -> _Transition:
    if not isinstance(extensions, ExtensionSet):
        raise DomainError("invalid_configuration", "The migration needs the explicit extension selection")
    feed = ChangeFeed()
    composition = HostComposition()
    excluded = []
    for contribution in host_contributions(feed, extensions, tables=tables):
        owner = getattr(contribution, "owner", None)
        if owner not in EXCLUDED_OWNERS:
            composition.add(contribution)
        elif type(contribution) is not StorageContribution:
            raise DomainError("invalid_installation", f"The host contribution {owner} is not storage this transition adds")
        else:
            excluded.append(contribution)
    if [item.owner for item in excluded] != list(EXCLUDED_OWNERS):
        raise DomainError("invalid_installation", "The host composition no longer carries exactly the two named agentic "
                          "storage contributions: " + ", ".join(EXCLUDED_OWNERS))
    _require_creates(excluded, "The additive contributions may only create schema objects")
    return _compile(extensions, composition.freeze(), host_assembly(feed, extensions, tables=tables), tuple(excluded))


def inspect_migration(paths: InstancePaths, *, extensions=NO_EXTENSIONS) -> dict:
    transition = _transition_for(extensions, tables=_recorded_tables(paths))
    return {**_static_report(paths, transition), **_observation(paths, transition)}


def _signed_plan(paths, transition):
    body = _plan_body(paths, transition)
    return {**body, "plan_digest": canonical_hash(body)}


def prepare_migration(paths: InstancePaths, *, extensions=NO_EXTENSIONS):
    transition = _transition_for(extensions, tables=_recorded_tables(paths))
    observation = _observation(paths, transition)
    if observation["state"] not in ("predecessor", "target"):
        raise DomainError("unsupported_schema", "The Operations store is not exactly the recognised predecessor or target "
                          "of this transition",
                          details={key: observation[key]
                                   for key in ("state", "identity", "application_id", "user_version", "problems")})
    return _signed_plan(paths, transition)


def _static_report(paths: InstancePaths, transition: _Transition) -> dict:
    _require_paths(paths)
    return {"format": PLAN_FORMAT, "transition": transition.name, "instance_root": str(paths.instance_root),
            "database": str(_database_path(paths)), "selected_extensions": list(transition.extensions.ids),
            "predecessor": _identity(transition.predecessor), "target": _identity(transition.target),
            "additions": transition.additions}


_plan_body = _static_report


@contextmanager
def _reading(connection, *, query_only=True):
    try:
        if query_only:
            connection.execute("PRAGMA query_only = ON")
        yield connection
    except sqlite3.Error as exc:
        raise DomainError("invalid_database", "The existing Operations database cannot be read") from exc
    finally:
        connection.close()


def _observation(paths: InstancePaths, transition: _Transition) -> dict:
    database = _database_path(paths)
    keys = ("state", "identity", "application_id", "user_version", "problems")
    if not os.path.lexists(database):
        return dict(zip(keys, ("missing", None, None, None, {})))
    _require_store_file(database)
    with _reading(_connect(database, "ro")) as connection:
        return dict(zip(keys, _recognise(connection, transition)))


def _pragmas(connection) -> tuple:
    return tuple(connection.execute(f"PRAGMA {name}").fetchone()[0] for name in ("application_id", "user_version"))


def _recognise(connection, transition: _Transition):
    application_id, user_version = _pragmas(connection)
    expected_version = transition.target.target.version
    identity = _stored_identity(connection)
    objects = read_objects(connection)
    pragmas = application_id == APPLICATION_ID and user_version == expected_version
    problems = {}
    for state, assembly, wanted in (("predecessor", transition.predecessor, transition.predecessor_objects),
                                    ("target", transition.target, transition.target_objects)):
        drift = differences(wanted.objects, objects)
        if pragmas and identity == _identity(assembly) and not drift:
            return state, identity, application_id, user_version, {}
        problems[state] = drift
    problems = {state: describe(drift) for state, drift in problems.items()}
    if application_id != APPLICATION_ID:
        problems["application_id"] = f"unexpected {application_id}; expected {APPLICATION_ID}"
    if user_version != expected_version:
        problems["user_version"] = f"unexpected {user_version}; expected {expected_version}"
    return "unknown", identity, application_id, user_version, problems


def _stored_identity(connection):
    try:
        rows = connection.execute(f'SELECT name, version, digest FROM "{IDENTITY_TABLE}"').fetchall()
    except sqlite3.Error:
        return None
    return dict(zip(("name", "version", "digest"), rows[0])) if len(rows) == 1 else None


def apply_migration(paths: InstancePaths, plan, *, backup, extensions=NO_EXTENSIONS, ownership=None) -> dict:
    transition = _transition_for(extensions, tables=_recorded_tables(paths, untouched=True))
    validated = _validated_plan(paths, plan, transition)
    return _apply_transition(paths, transition, validated, backup=backup, ownership=ownership)


def _apply_transition(paths, transition, validated, *, backup, ownership=None, inside=None, readback=None, phases=None,
                      trial=False, before_transaction=None, after_transaction=None):
    """``inside(connection)`` runs in the transaction after the DDL; ``readback`` composes the target from a connection
    or path; ``*_transaction(connection)`` are for settings SQLite ignores inside one; ``phases`` receives seconds;
    ``backup`` is a path or a callable that may answer None."""
    clock = time.monotonic()

    def phase(name):
        nonlocal clock
        if phases is not None:
            now = time.monotonic()
            phases[name] = round(now - clock, 3)
            clock = now

    owner = InstanceOwnership(paths).acquire() if ownership is None else _caller_ownership(paths, ownership)
    try:
        owner.verify()
        database = _database_path(paths)
        _require_store_file(database)
        connection = _connect(database, "rw")
        try:
            owner.verify()
            state, identity, application_id, user_version, problems = _recognise(connection, transition)
            _require_schema_version(transition, application_id, user_version,
                                    "The existing store is not this Operations target schema version")
            phase("recognise")
            if trial and state == "predecessor":
                _try_additions(connection, transition, inside)
                phase("trial")
            _require_integrity(connection)
            phase("integrity")
            if state == "target":
                return _report(paths, transition, validated, applied=False, already_migrated=True, backup=None)
            if state != "predecessor":
                raise DomainError("unsupported_schema", "The Operations store is not exactly the predecessor of this "
                                  "transition; refusing to repair or infer it",
                                  details={"state": state, "identity": identity, "problems": problems})
            _require_store(connection, transition, "predecessor")
            owner.verify()
            preserved = _pragmas(connection)
            try:
                destination = backup() if callable(backup) else backup
                backup_report = None if destination is None else _publish_backup(connection, destination, transition)
            except DomainError as exc:
                # The step marks it as the copy's failure, whatever its kind.
                raise DomainError(exc.code, exc.message, retryable=exc.retryable,
                                  details={**(exc.details or {}), "step": COPY_STEP}) from exc
            phase("backup")
            owner.verify()
            if before_transaction is not None:
                before_transaction(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                owner.verify()
                _require_store(connection, transition, "predecessor")
                _execute_additions(connection, transition.contributions)
                if inside is not None:
                    inside(connection)
                _update_identity(connection, transition.target)
                if readback is not None and readback(connection).target != transition.target.target:
                    raise DomainError("unsupported_schema", "The store's record read back does not compose the target")
                _require_store(connection, transition, "target")
                _require_references(connection)
                if _pragmas(connection) != preserved:
                    raise DomainError("unsupported_schema", "The transition changed an application id or user version")
                connection.commit()
                phase("transaction")
                if after_transaction is not None:
                    after_transaction(connection)
            except BaseException:
                connection.rollback()
                raise
        except sqlite3.Error as exc:
            raise DomainError("storage_error", "The existing Operations database could not be read or migrated") from exc
        finally:
            connection.close()
        owner.verify()
        # already committed, so a failure from here on is only reported
        try:
            assembly = transition.target if readback is None else readback(database)
            Database(database, assembly=assembly).open_existing().close()
            phase("open")
        except DomainError as exc:
            raise DomainError("migration_verification_failed", "The transition committed but the result does not open "
                              "through the target composition; report it, never restart the old host",
                              details={"backup": backup_report and backup_report["path"]}) from exc
        return _report(paths, transition, validated, applied=True, already_migrated=False, backup=backup_report)
    finally:
        if ownership is None:
            owner.release()


def _report(paths, transition, plan, *, applied, already_migrated, backup) -> dict:
    return {**_static_report(paths, transition), "plan_digest": plan["plan_digest"], "applied": applied,
            "already_migrated": already_migrated, "backup": backup}


def _validated_plan(paths, plan, transition: _Transition) -> dict:
    if not isinstance(plan, dict):
        raise DomainError("invalid_configuration", "The saved migration plan is missing")
    body = dict(plan)
    digest = body.pop("plan_digest", None)
    if set(body) != PLAN_KEYS - {"plan_digest"}:
        raise DomainError("invalid_configuration", "The saved migration plan has an unexpected shape")
    if type(body["format"]) is not int or body["format"] != PLAN_FORMAT or body["transition"] != transition.name:
        raise DomainError("invalid_configuration", "The saved migration plan is not this transition")
    if not isinstance(digest, str) or canonical_hash(body) != digest:
        raise DomainError("operation_conflict", "The saved migration plan was changed or corrupted after preparation")
    expected = _plan_body(paths, transition)
    if body != expected:
        shown = ("instance_root", "database", "selected_extensions")
        raise DomainError("operation_conflict", "The saved migration plan does not describe this instance, extension "
                          "selection and compiled composition; prepare it again",
                          details={"plan": {key: body[key] for key in shown},
                                   "expected": {key: expected[key] for key in shown}})
    return plan


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _reject_constant(value):
    raise ValueError(value)


def _read_plan(path) -> dict:
    path = Path(path)
    if not path.is_absolute():
        raise DomainError("invalid_configuration", "The saved migration plan needs an explicit absolute path")
    raw = read_private_file(path, max_bytes=MAX_PLAN_BYTES)
    try:
        plan = json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject_constant)
    except (ValueError, TypeError) as exc:
        raise DomainError("invalid_configuration", "The saved migration plan is not valid JSON") from exc
    if not isinstance(plan, dict):
        raise DomainError("invalid_configuration", "The saved migration plan is not a JSON object")
    return plan


def _require_paths(paths) -> None:
    if not isinstance(paths, InstancePaths):
        raise DomainError("invalid_configuration", "The migration needs the explicit instance paths")


def _database_path(paths: InstancePaths) -> Path:
    _require_paths(paths)
    try:
        return paths.database
    except InstancePathError as exc:
        raise DomainError("invalid_configuration", f"The Operations database path is unsafe: {exc}") from exc


def _caller_ownership(paths: InstancePaths, ownership) -> InstanceOwnership:
    if not isinstance(ownership, InstanceOwnership):
        raise DomainError("invalid_configuration", "The supplied ownership is not the instance lifetime owner")
    if not ownership.held:
        raise DomainError("ownership_lost", "The supplied instance ownership is not held")
    try:
        supplied = ownership.path
    except InstancePathError as exc:
        raise DomainError("ownership_lost", "The supplied instance ownership path is unsafe") from exc
    try:
        lifetime = paths.runtime / LOCK_NAME
    except InstancePathError as exc:
        raise DomainError("invalid_configuration", f"The instance lifetime path is unsafe: {exc}") from exc
    if supplied != lifetime:
        raise DomainError("invalid_configuration", "The supplied instance ownership belongs to another instance "
                          "lifetime path")
    ownership.verify()
    return ownership


def _plain_file(info):
    return not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)


def _require_store_file(path: Path) -> None:
    try:
        info = private_files.stat_folder(path)
    except OSError as exc:
        raise DomainError("invalid_database", "The existing Operations database is missing") from exc
    if not _plain_file(info):
        raise DomainError("invalid_database", "The existing Operations database is not a plain regular file")
    if not private_files.is_mine(info):
        raise DomainError("invalid_configuration", "The existing Operations database is not owned by this user")


def _readonly_uri(database: Path) -> str:
    # A read-only open must neither create a WAL file nor ignore pending WAL content.
    wal, shm = Path(str(database) + "-wal"), Path(str(database) + "-shm")
    wal_exists, shm_exists = os.path.lexists(wal), os.path.lexists(shm)
    if wal_exists != shm_exists:
        raise DomainError("invalid_database", "The Operations store has an incomplete SQLite WAL/shm sidecar pair; a "
                          "safe offline inspection needs a fully checkpointed store (main file only) or a complete "
                          "-wal and -shm pair. This command never checkpoints, deletes, copies or ignores WAL content",
                          details={"wal": wal_exists, "shm": shm_exists})
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    if not wal_exists:
        return uri + "&immutable=1"
    for sidecar in (wal, shm):
        try:
            info = private_files.stat_folder(sidecar)
        except OSError as exc:
            raise DomainError("invalid_database", "A SQLite sidecar of the Operations store is unavailable") from exc
        if not _plain_file(info) or not private_files.is_mine(info):
            raise DomainError("invalid_database", "A SQLite sidecar of the Operations store is not a plain file owned "
                              "by this user")
    return uri


def _recorded_tables(paths: InstancePaths, *, untouched=False):
    """``untouched`` reads a copy, for callers without the lock: any WAL state is accepted, the store is not written."""
    database = _database_path(paths)
    if not os.path.lexists(database):
        return ()
    _require_store_file(database)
    if not untouched:
        with _reading(_connect(database, "ro")) as connection:
            return recorded(connection)
    with private_files.temporary_folder(folder=database.parent, prefix=".extension-tables-") as folder:
        copy = Path(folder) / database.name
        shutil.copyfile(database, copy)
        if os.path.lexists(str(database) + "-wal"):
            shutil.copyfile(str(database) + "-wal", str(copy) + "-wal")
        try:
            connection = sqlite3.connect(copy)
        except sqlite3.Error as exc:
            raise DomainError("invalid_database", "The existing Operations database cannot be read") from exc
        with _reading(connection, query_only=False):
            return recorded(connection)


def _connect(database: Path, mode: str):
    if mode not in ("ro", "rw"):
        raise ValueError("Unsupported database mode")
    uri = _readonly_uri(database) if mode == "ro" else Path(database).resolve().as_uri() + "?mode=rw"
    try:
        connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS)
    except sqlite3.Error as exc:
        raise DomainError("invalid_database", "The existing Operations database cannot be opened") from exc
    install_sql_functions(connection)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _require_integrity(connection) -> None:
    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise DomainError("invalid_database", "The existing Operations database failed its integrity check")
    _require_references(connection)


def _require_references(connection) -> None:
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DomainError("invalid_database", "The existing Operations database contains invalid references")


def _require_schema_version(transition, application_id, user_version, message) -> None:
    if application_id != APPLICATION_ID or user_version != transition.target.target.version:
        raise DomainError("unsupported_schema", message,
                          details={"application_id": application_id, "user_version": user_version})


def _require_store(connection, transition: _Transition, expected: str) -> None:
    state, identity, application_id, user_version, problems = _recognise(connection, transition)
    if state != expected:
        raise DomainError("unsupported_schema", f"The store is not exactly the recognised {expected} of this transition",
                          details={"state": state, "identity": identity, "problems": problems})
    _require_schema_version(transition, application_id, user_version,
                            "The store is not this Operations target schema version")


def _execute_additions(connection, contributions) -> None:
    for contribution in contributions:
        for statement in contribution.schema:
            connection.execute(statement)


def _try_additions(connection, transition, inside) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        _execute_additions(connection, transition.contributions)
        if inside is not None:
            inside(connection)
    except sqlite3.IntegrityError as exc:
        raise DomainError("tables_do_not_fit_rows", f"A statement does not fit the rows ({type(exc).__name__})") from None
    except sqlite3.Error as exc:
        raise DomainError("tables_statement_failed", f"A statement failed ({type(exc).__name__})") from None
    finally:
        connection.rollback()


def _update_identity(connection, target: Assembly) -> None:
    query = f'SELECT id, name, version, created_at FROM "{IDENTITY_TABLE}"'
    before = connection.execute(query).fetchall()
    if (len(before) != 1 or before[0][0] != "target"
            or (before[0][1], before[0][2]) != (target.target.name, target.target.version)):
        raise DomainError("unsupported_schema", "The stored target identity cannot be updated by this transition")
    changed = connection.execute(f'UPDATE "{IDENTITY_TABLE}" SET digest = ? WHERE id = \'target\'',
                                 (target.target.digest,))
    if changed.rowcount != 1:
        raise DomainError("unsupported_schema", "The stored target identity was not updated exactly once")
    if [tuple(row) for row in connection.execute(query).fetchall()] != [tuple(row) for row in before]:
        raise DomainError("unsupported_schema", "The transition changed more than the target identity digest")


def _publish_backup(connection, destination, transition: _Transition) -> dict:
    destination = Path(destination)
    if not destination.is_absolute():
        raise DomainError("invalid_configuration", "The backup destination needs an explicit absolute path")
    if ".." in destination.parts or "\0" in str(destination):
        raise DomainError("invalid_configuration", "The backup destination contains an invalid path component")
    destination = Path(os.path.abspath(destination))
    require_private_directory(destination.parent)
    if os.path.lexists(destination):
        raise DomainError("backup_exists", _BACKUP_EXISTS)
    descriptor, name = private_files.make_temporary_file(folder=str(destination.parent), prefix=BACKUP_PREFIX,
                                                         suffix=".sqlite3")
    os.close(descriptor)
    temporary = Path(name)
    started = time.monotonic()

    def deadline(_status, _remaining, _total):
        if time.monotonic() - started > BACKUP_DEADLINE_SECONDS:
            raise DomainError("busy", "The verified backup exceeded its bounded deadline", retryable=True)

    try:
        try:
            target = sqlite3.connect(str(temporary))
            try:
                connection.backup(target, pages=128, progress=deadline, sleep=0.05)
                # The copy inherits WAL mode, and a backup must be one self-contained file.
                if target.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
                    raise DomainError("invalid_backup", "The backup copy did not become a self-contained store")
            finally:
                target.close()
        except sqlite3.Error as exc:
            raise DomainError("invalid_backup", "The verified backup could not be written") from exc
        Database(temporary, assembly=transition.predecessor).validate_snapshot(temporary)
        with temporary.open("r+b") as handle:  # Windows flushes only a handle that may write
            os.fsync(handle.fileno())
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        written = os.lstat(temporary)
        try:
            private_files.link_entry(temporary.parent, temporary.name, destination.name,
                                     target_folder=destination.parent, follow_symlinks=True)
        except FileExistsError as exc:
            raise DomainError("backup_exists", _BACKUP_EXISTS) from exc
        fsync_directory(destination.parent)
        published = private_files.stat_folder(destination)
        if (not stat.S_ISREG(published.st_mode) or not private_files.is_private_and_mine(published)
                or (published.st_dev, published.st_ino) != (written.st_dev, written.st_ino)):
            raise DomainError("invalid_backup", "The published backup is not the private file this transition wrote")
        return {"path": str(destination), "sha256": digest}
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(temporary) + suffix).unlink()
            except OSError:
                pass


def extension_transition(previous, selected, *, tables):
    if (not isinstance(previous, ExtensionSet) or not isinstance(selected, ExtensionSet)
            or not set(previous.ids) < set(selected.ids)):
        raise DomainError("invalid_installation", "Extension storage requires a strictly additive selection")
    predecessor = host_assembly(ChangeFeed(), previous, tables=tables)
    target = host_assembly(ChangeFeed(), selected, tables=tables)
    old_owners = {item.owner for item in previous.storage()}
    contributions = tuple(item for item in selected.storage() if item.owner not in old_owners)
    _require_creates(contributions, "An extension install may only create schema objects")
    return _compile(selected, predecessor, target, contributions, name="v1.3-extension-addition-1")


def _recorded_statements(record, owner):
    return tuple(record[owner].schema) if owner in record else ()


class _Statements:
    def __init__(self, schema):
        self.schema = tuple(schema)


def tables_transition(selection, tables, rows):
    """(transition, inside, readback) for ``_apply_transition``; ``rows`` come from ``extension_tables.row_of``."""
    if not isinstance(selection, ExtensionSet):
        raise DomainError("invalid_configuration", "The tables need the explicit extension selection")
    by_owner = {item.owner: item for item in tables}
    earlier = dict(by_owner)
    statements = [] if extension_tables.RECORD_OWNER in by_owner else [extension_tables.RECORD_DDL]
    for row in rows:
        contribution = extension_tables.contribution_of(row)
        done = _recorded_statements(by_owner, contribution.owner)
        if tuple(contribution.schema[:len(done)]) != done:
            raise DomainError("invalid_installation", "A table update can only add statements")
        statements.extend(contribution.schema[len(done):])
        by_owner[contribution.owner] = contribution
    record = by_owner.pop(extension_tables.RECORD_OWNER, extension_tables.record_contribution())
    target_tables = (record, *(by_owner[owner] for owner in sorted(by_owner)))
    feed = ChangeFeed()
    predecessor = host_assembly(feed, selection, tables=tables)
    before = compile_target(predecessor)
    try:
        target = host_assembly(feed, selection, tables=target_tables)
        after = compile_target(target)
    except (AssemblyError, sqlite3.Error) as exc:
        details = None
        for row in rows:
            contribution = extension_tables.contribution_of(row)
            taken = extension_tables.first_taken(row["id"], contribution.schema,
                                                 _recorded_statements(earlier, contribution.owner), before.objects)
            if taken is not None:
                details = {"reason": extension_tables.TAKEN, "kind": taken[0], "name": taken[1]}
                break
        raise DomainError("invalid_installation", f"they do not fit the store: {exc}", details=details) from None
    transition = _Transition(selection, predecessor, target, (_Statements(statements),), _additions(before, after),
                             before, after, name="extension-tables-1")

    def inside(connection):
        connection.executemany(
            f"INSERT INTO {extension_tables.RECORD_TABLE} (id, version, contribution) VALUES (:id, :version, :contribution) "
            "ON CONFLICT(id) DO UPDATE SET version = excluded.version, contribution = excluded.contribution", rows)

    def readback(source):
        return host_assembly(ChangeFeed(), selection, tables=recorded(source))

    return transition, inside, readback


def apply_tables(paths, transition, *, inside, readback, backup, ownership=None, phases=None):
    plan = _signed_plan(paths, transition)
    if transition.predecessor.target == transition.target.target:
        # reached after a start that stopped between commit and finish
        Database(paths.database, assembly=readback(paths.database)).open_existing().close()
        return _report(paths, transition, plan, applied=False, already_migrated=True, backup=None)
    return _apply_transition(paths, transition, plan, backup=backup, ownership=ownership, inside=inside,
                             readback=readback, phases=phases, trial=True)


def prepare_extension_storage(paths, *, previous, selected):
    transition = extension_transition(previous, selected, tables=_recorded_tables(paths))
    observed = _observation(paths, transition)
    if observed["state"] not in ("predecessor", "target"):
        raise DomainError("unsupported_schema", "The installed schema does not match this extension addition",
                          details=observed)
    return _signed_plan(paths, transition)


def apply_extension_storage(paths, plan, *, previous, selected, backup, ownership):
    transition = extension_transition(previous, selected, tables=_recorded_tables(paths, untouched=True))
    validated = _validated_plan(paths, plan, transition)
    if transition.predecessor.target == transition.target.target:
        _caller_ownership(paths, ownership)
        Database(paths.database, assembly=transition.target).validate_snapshot(paths.database)
        return _report(paths, transition, validated, applied=False, already_migrated=True, backup=None)
    return _apply_transition(paths, transition, validated, backup=backup, ownership=ownership)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("inspect", "read-only recognition of the installed Operations store"),
                            ("prepare", "read-only canonical plan for the transition (print or --save)"),
                            ("apply", "apply a saved plan offline under the instance lifetime lock")):
        command = commands.add_parser(name, help=help_text)
        add_instance_arguments(command)
        command.add_argument("--extensions-config", type=Path, default=None,
                             help="Explicit extension selection in the trusted installation-config format")
        if name == "prepare":
            command.add_argument("--save", type=Path, default=None, help="New private 0600 file for the plan")
        if name == "apply":
            command.add_argument("--plan", type=Path, required=True, help="The saved plan file (0600 in a 0700 dir)")
            command.add_argument("--backup", type=Path, required=True,
                                 help="New backup file (explicit path in an existing owned 0700 directory)")
    options = parser.parse_args(argv)
    try:
        paths = instance_paths_from_arguments(options, required=())
        extensions = _selected_extensions(options.extensions_config)
        if options.command == "inspect":
            result = inspect_migration(paths, extensions=extensions)
        elif options.command == "prepare":
            result = prepare_migration(paths, extensions=extensions)
            if options.save is not None:
                _save_plan(result, options.save)
        else:
            result = apply_migration(paths, _read_plan(options.plan), backup=options.backup, extensions=extensions)
        response = {"ok": True, "result": result}
    except DomainError as exc:
        response = {"ok": False, "error": exc.to_dict()}
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        response = {"ok": False, "error": {"code": "invalid_request", "message": str(exc), "retryable": False}}
    sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
    return 0 if response["ok"] else 1


def _selected_extensions(path):
    if path is None:
        return NO_EXTENSIONS
    from qorqut.extensions import select
    from qorqut.installation import extensions_configuration
    return select(extensions_configuration(path)["extensions"])


def _save_plan(plan, path: Path) -> None:
    path = Path(path)
    if not path.is_absolute():
        raise DomainError("invalid_configuration", "The plan destination needs an explicit absolute path")
    write_private_file(path.parent, path.name, (json.dumps(plan, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


if __name__ == "__main__":
    raise SystemExit(main())
