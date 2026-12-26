"""Private, verified SQLite/authored-file generations and closed restore rehearsals."""

from contextlib import closing, contextmanager, ExitStack
from datetime import UTC, datetime
import errno
from functools import partial
import hashlib
from importlib.metadata import version as package_version
import json
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import tarfile
from uuid import UUID

from qorqut.catalog.packages import content_hash, files_digest
from qorqut_operations.contracts import DomainError, canonical_bytes, freeze, plain, utc_now
from qorqut_system import platform, private_files
from qorqut_system.errors import PrivateFileError
from qorqut.migration.authority import AuthorityError
from qorqut.migration.snapshots import (SourceManifest, _digest, _fsync_directory,
    folder_modes, restore_snapshot, set_folder_modes, verify_snapshot)
from qorqut_operations.storage.paths import registered_path
from qorqut_operations.storage.safe_io import TEMPORARY_PREFIXES, atomic_write, directory as open_directory
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import RECORD_OWNER, recorded
from qorqut.extension_registry import app_version
from qorqut.composition.locations import project_root, document_root
from qorqut.service.changes import ChangeFeed
from qorqut_operations.storage.database import Database
from qorqut_context.integration.recovery import CAPTURE_DIRECTORY, ContextRecovery
from . import installation_parts
from .exports import build_exports, snapshot_connection
from .maintenance_gate import REHEARSAL_MESSAGE
from .start_check import check_start
from qorqut_operations.storage.repositories import decode_row


LOGGER = logging.getLogger(__name__)
ROOT_AUTHORED = ("CLAUDE.md", "README.md", ".gitignore", ".gitattributes", "context", "files", "agents", "learnings", "routines")
# ``.qorqut`` is the per-agent private directory inside an agent workspace; ``.runtime`` the instance runtime state.
SKIP_DIRECTORIES = frozenset({".git", ".qorqut", ".bazarlyk", ".runtime", ".contextbase", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv", "exports"})
PRIVATE_RUNTIME_FILES = (".runtime/browser-session.key", ".runtime/maintenance", ".env")


# The owner reads the documents part's name for every refusal of the authored files themselves.
_DOCUMENTS = installation_parts.owner_name("documents")


def _out_of_space(error):
    """Whether a write found no space left, anywhere among the causes: the system's own refusal, a spent quota or SQLite's
    full. A program that only reports that it failed, as restic does, leaves nothing to know this by."""
    while error is not None:
        if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            return True
        if isinstance(error, sqlite3.Error) and (getattr(error, "sqlite_errorcode", None) or 0) & 0xff == sqlite3.SQLITE_FULL:
            return True
        error = error.__cause__
    return False


def _identity(value):
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (TypeError, AttributeError, ValueError) as exc:
        raise DomainError("validation_error", "Backup generation requires a canonical UUID") from exc
    return value


# A browser folder at the top of a project holds a live Chrome profile, downloads and setup projection.
# It is private runtime state: not authored context, and full of sockets, links and cookies a backup must never read.
# A folder named ``code`` at the top of a project holds source checkouts and is not authored material.
PRIVATE_PROJECT_DIRECTORIES = frozenset({"browser", "code"})
SUBPROJECTS = "subprojects"


def _inside(path, base):
    return path == base or base in path.parents


def _session_link(child):
    """The owner's link ``agents/<type>/sessions/<name>`` to a session folder ``agents/<uuid>``: the folder is saved on its own."""
    parent = child.parent
    if parent.name != "sessions" or parent.parent.parent.name != "agents":
        return False
    return Path(os.path.realpath(child)).parent == Path(os.path.realpath(parent.parent.parent))


def _unreadable(root, error):
    """``os.walk`` passes over a folder it cannot list; a backup without that folder's files is not complete."""
    if isinstance(error, FileNotFoundError):
        return  # removed since its parent was listed: it has no files to save
    path = installation_parts.shown(Path(error.filename).relative_to(root).as_posix())
    raise DomainError("backup_incomplete", f"Authored backup source folder cannot be read: {path}",
                      details={"parts": [_DOCUMENTS], "path": path}) from error


def _walk(path, root=None, *, skip=SKIP_DIRECTORIES, top_skip=frozenset()):
    """The ordinary files below ``path``. An error names a folder as it lies below ``root``, or below ``path`` without one."""
    if path.is_symlink():
        raise DomainError("backup_incomplete", "Authored backup sources cannot be symbolic links",
                          details={"parts": [_DOCUMENTS]})
    if not path.exists():
        return
    if path.is_file():
        yield path
        return
    if not path.is_dir():
        raise DomainError("backup_incomplete", "Authored backup source is not an ordinary file or directory",
                          details={"parts": [_DOCUMENTS]})
    for parent, directories, names in os.walk(path, onerror=partial(_unreadable, root or path), followlinks=False):
        omitted = top_skip if Path(parent) == path else frozenset()
        directories[:] = sorted(name for name in directories if name not in skip and name not in omitted)
        for name in [*directories, *sorted(names)]:
            child = Path(parent) / name
            if child.is_symlink() and _session_link(child):
                continue
            if child.is_symlink() or not (child.is_file() or child.is_dir()):
                raise DomainError("backup_incomplete", "Authored backup sources contain a link or special file",
                                  details={"parts": [_DOCUMENTS]})
            if child.is_file() and not name.startswith(TEMPORARY_PREFIXES):
                yield child


def external_worker(root, row) -> bool:
    """A credential-less registration outside the operations root (a delegated worker's scratch workspace)."""
    return not row["credential_id"] and Path(row["workspace"]).is_absolute() and not Path(row["workspace"]).is_relative_to(root)


def project_entries(connection, instance):
    """The registered projects as the authored manifest records them, from the instance's own path contract.

    Pure derivation from the registered rows and ``InstancePaths``: a project's folder is
    ``projects/<slug>``-relative, exactly the shape a backup emits and verification demands."""
    root = instance.operations
    return [{"slug": project["slug"], "root": project_root(instance, project).relative_to(root).as_posix()}
            for project in connection.execute("SELECT * FROM projects ORDER BY id")]


def require_target_projects(manifest, database_path, instance):
    """Raise ``ValueError`` unless the authored manifest's projects are exactly this database's.

    A backup's projects must equal what its captured database and the instance paths derive."""
    connection = snapshot_connection(database_path)
    try:
        expected = project_entries(connection, instance)
    finally:
        connection.close()
    if [dict(item) for item in manifest.data["projects"]] != expected:
        raise AuthorityError("snapshot_invalid",
                             "The authored projects differ from the captured database and the instance layout")


def _title(row):
    title = json.loads(row["metadata_json"] or "{}").get("title")
    return title.strip() if isinstance(title, str) and title.strip() else PurePosixPath(row["path"]).name


def _differs(rows):
    """What the owner can do about documents whose files were changed outside Qorqbot, without a path."""
    name = _title(rows[0])
    if len(rows) == 1:
        return (f'No backup can be made, because the document "{name}" differs from the version that Qorqbot saved. Open it in '
                "Qorqbot, check it, make a small change and save it. Then the next backup can be made.")
    return (f'No backup can be made, because the document "{name}" and {len(rows) - 1} more differ from the versions that Qorqbot '
            "saved. Open each of them in Qorqbot, check it, make a small change and save it. Then the next backup can be made.")


def authored_inventory(snapshot, instance, *, skip_external_workers=False, original=None, changed=None):
    """Bind registered hashes to one DB snapshot; unrelated code roots are not walked. ``original`` is the operations root
    that the snapshot's absolute paths name, when ``instance`` is a copy that lies elsewhere. A document with other content
    refuses the inventory, or goes with its title into the list ``changed`` when there is one."""
    root, paths = instance.operations, set()
    original = original or root

    def located(value):
        """A stored path, which can be absolute, in the folder that is read here."""
        value = Path(value)
        return registered_path(root, value.relative_to(original) if value.is_relative_to(original) else value)

    connection = snapshot_connection(snapshot)
    try:
        if connection.execute("SELECT 1 FROM resource_claims LIMIT 1").fetchone():
            raise DomainError("backup_incomplete", "Finish or recover claimed file applications before backing up",
                              retryable=True, details={"owner_message": installation_parts.CHANGE_NOT_FINISHED})
        projects = {row["id"]: decode_row(row) for row in connection.execute("SELECT * FROM projects ORDER BY id")}
        project_manifest = project_entries(connection, instance)
        parents = {project.get("parent_id") for project in projects.values()}
        for project in projects.values():
            folder = project_root(instance, project)
            if not folder.is_dir():
                raise DomainError("backup_incomplete", "Registered project data folder is missing",
                                  details={"parts": [_DOCUMENTS]})
            # A project's subprojects sit in its subprojects folder and are walked as their own projects, with their
            # own private folders left out.
            skip = PRIVATE_PROJECT_DIRECTORIES | ({SUBPROJECTS} if project["id"] in parents else frozenset())
            paths.update(_walk(folder, root, top_skip=skip))
        graph = instance.context
        for name in (*ROOT_AUTHORED, "notes", *PRIVATE_RUNTIME_FILES):     # "notes": those of no project
            # The Context repository's authority is the generation's required Context component (Git objects, refs and
            # the separate runtime), never a walk of its checkout, wherever the instance places it.
            paths.update(path for path in _walk(registered_path(root, name), root) if not _inside(path, graph))
        differing = []
        for row in connection.execute("SELECT * FROM documents ORDER BY id"):
            project = None if row["project_id"] is None else projects[row["project_id"]]
            path = registered_path(root, document_root(instance, project, row["path"]) / row["path"])
            expected = row["content_hash"]
            if row["availability"] != "ready" or not expected or not path.is_file():
                raise DomainError("backup_incomplete", "Registered document bytes do not match the database snapshot",
                                  details={"document_id": row["id"], "parts": [_DOCUMENTS]})
            if _digest(path) != expected.removeprefix("sha256:"):
                differing.append(row)
            paths.add(path)
        if changed is not None:
            changed += map(_title, differing)
        elif differing:
            raise DomainError("backup_incomplete", "Registered document bytes do not match the database snapshot",
                              details={"document_id": differing[0]["id"], "owner_message": _differs(differing)})
        artifact_digests = []
        for row in connection.execute("SELECT * FROM artifacts ORDER BY kind, artifact_id, version"):
            directory = located(row["stored_path"])
            if not directory.is_relative_to(instance.runtime / "artifacts") or not directory.is_dir():
                raise DomainError("backup_incomplete", "Published artifact directory is missing or outside its store",
                                  details={"parts": [_DOCUMENTS]})
            artifact_files = {path.relative_to(directory).as_posix(): path.read_bytes() for path in _walk(directory, root, skip=frozenset())}
            if files_digest(artifact_files) != row["digest"]:
                raise DomainError("backup_incomplete", "Published artifact bytes no longer match their pinned digest",
                                  details={"parts": [_DOCUMENTS]})
            paths.update(directory / name for name in artifact_files)
            artifact_digests.append({key: row[key] for key in ("kind", "artifact_id", "version", "digest")})
        for raw in connection.execute("SELECT * FROM machine_registrations ORDER BY id"):
            row = decode_row(raw)
            if skip_external_workers and external_worker(original, row):
                continue
            workspace = located(row["workspace"])
            for name, expected in row["projection_json"].get("files", {}).items():
                path = registered_path(root, registered_path(workspace, name))
                if not path.is_file() or content_hash(path.read_bytes()) != expected:
                    raise DomainError("backup_incomplete", "Prepared bootstrap bytes differ from their registration",
                                      details={"registration_id": row["id"], "file": name,
                                               "parts": [_DOCUMENTS]})
                paths.add(path)
            if row["credential_id"]:
                credential = connection.execute("SELECT token_hash FROM credentials WHERE id=?", (row["credential_id"],)).fetchone()
                path = registered_path(root, workspace / ".qorqut/credential")
                if (not credential or not path.is_file()
                        or hashlib.sha256(path.read_bytes().strip()).hexdigest() != credential["token_hash"]):
                    raise DomainError("backup_incomplete", "Prepared credential bytes differ from their registration",
                                      details={"parts": [_DOCUMENTS]})
                paths.add(path)
        files = []
        for path in sorted(paths):
            before, digest = path.stat(), _digest(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                raise DomainError("backup_incomplete", "Authored source changed while being captured", retryable=True,
                                  details={"owner_message": installation_parts.SOMETHING_CHANGED})
            files.append({"path": path.relative_to(root).as_posix(), "size": before.st_size,
                          "mode": stat.S_IMODE(before.st_mode) & 0o777, "sha256": digest})
        return SourceManifest({"schema_version": 1, "importer_version": "1", "source_root": str(root),
            "projects": project_manifest, "files": files, "artifact_digests": artifact_digests})
    finally:
        connection.close()


def _authored_folders(manifest):
    """The folders above the authored files, with their rights."""
    names = {parent for item in manifest.data["files"] for parent in PurePosixPath(item["path"]).parents if parent.parts}
    return [{"path": name.as_posix(), "mode": private_files.mode_of((manifest.root / name).lstat())}
            for name in sorted(names)]


def _capture_authored(manifest, destination, check):
    destination.mkdir(mode=0o700)
    atomic_write(destination / "manifest.json", canonical_bytes(manifest.data) + b"\n")
    with (destination / "sources.tar").open("xb") as stream:
        private_files.set_private(stream.name)
        with tarfile.open(fileobj=stream, mode="w:", format=tarfile.PAX_FORMAT) as archive:
            for item in manifest.data["files"]:
                check()
                path = registered_path(manifest.root, item["path"])
                info = tarfile.TarInfo(item["path"])
                info.size, info.mode = item["size"], item["mode"]
                with path.open("rb") as source:
                    archive.addfile(info, source)
        stream.flush()
        os.fsync(stream.fileno())
    verify_snapshot(destination)
    _fsync_directory(destination)


def snapshot_database(database, extensions, snapshot):
    """The ``Database`` a saved store is verified and restored with: composed from that store's own record of extension
    tables and the running selection ``extensions``, not from the running store's.

    So a generation saved before an extension made its tables verifies and restores after they were made, and one saved
    with them restores after the extension was removed. When neither the saved store nor the running one records
    anything, or the saved store composes exactly the running target, it is the running ``database`` itself, as before
    the record existed. The saved store must be readable on this first read. Falling back to the running composition
    could hide a failed read if the next one succeeds. A recorded row that is refused refuses the generation
    (``invalid_backup``) before anything composes or compiles it."""
    try:
        path = Path(snapshot).resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            tables = recorded(connection)
    except sqlite3.Error as exc:
        raise DomainError("invalid_backup", "Snapshot cannot be read") from exc
    except DomainError as exc:
        if exc.code != "invalid_database":
            raise
        raise DomainError("invalid_backup", exc.message) from exc
    if not tables and RECORD_OWNER not in database.assembly.owners:
        return database
    assembly = host_assembly(ChangeFeed(), extensions, tables=tables)
    if assembly.target == database.assembly.target:
        return database
    return Database(path, assembly=assembly, busy_timeout=database.busy_timeout)


def _invalid_destination():
    return DomainError("invalid_restore", "Restore rehearsal requires an empty, separate directory")


def _entry(parent, name):
    try:
        return private_files.stat_entry(parent, name)
    except FileNotFoundError:
        return None


def _recreate_empty(parent, name, original, staging, error):
    """Best effort after a failed publication. Never change permissions on a public name."""
    try:
        if _entry(parent, name) is not None:
            error.add_note("Could not recreate the empty restore directory because its name is occupied.")
            return
        if platform.family() == "windows":
            # Windows applies the private access list by path after mkdir. Do that inside
            # the private stage, then install the finished empty directory exclusively.
            private_files.make_folder(staging, ".restore-empty")
            private_files.rename_entry_exclusive(staging, ".restore-empty", name, target_folder=parent)
        else:
            private_files.make_folder(parent, name, mode=private_files.mode_of(original, mask=0o700))
    except Exception:
        error.add_note("Could not recreate the empty restore directory after publication failed.")


def _publish_restore(parent, source, name, *, source_folder=None):
    """Give ``source`` the destination's ``name`` in ``parent``; it is in ``source_folder`` if not beside it."""
    # Retry a transient sharing violation once. Both attempts must refuse even
    # an empty directory that appeared after the original was removed.
    for attempt in range(2):
        try:
            if source_folder is None:
                private_files.rename_entry_exclusive(parent, source, name)
            else:
                private_files.rename_entry_exclusive(source_folder, source, name, target_folder=parent)
            return
        except OSError as error:
            if isinstance(error, FileExistsError) or error.errno == errno.ENOTEMPTY:
                raise _invalid_destination() from None
            if not isinstance(error, PermissionError):
                raise
            try:
                current = _entry(parent, name)
            except (OSError, PrivateFileError):
                error.add_note("Could not check the restore destination after publication failed.")
            else:
                if current is not None:
                    raise _invalid_destination() from None
                if not attempt:
                    continue
            raise


@contextmanager
def _destination_checks():
    """Translate path refusals only while checking or removing the destination."""
    try:
        yield
    except DomainError as error:
        if error.code != "forbidden":
            raise
        raise _invalid_destination() from None
    except PrivateFileError:
        raise _invalid_destination() from None
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENOTEMPTY, errno.EEXIST):
            raise _invalid_destination() from None
        raise


@contextmanager
def _restore_publication(destination, prefix):
    """Record the destination, hold a new private folder beside it and yield ``(folder, publish)``.

    ``publish()`` installs the folder itself and ``publish(root)`` installs the entry ``root`` inside it, only
    over a name that is still vacant. A caller of the second form removes the folder; after a failure it is
    removed here if the caller has not.
    """
    name = destination.name
    with ExitStack() as opened:
        with _destination_checks():
            with open_directory(destination.parent, create=True) as checked:
                parent = opened.enter_context(closing(private_files.duplicate_folder(checked)))
            original = _entry(parent, name)
            if original is not None:
                if not stat.S_ISDIR(original.st_mode):
                    raise _invalid_destination()
                # Keep the directory open through staging so Unix cannot reuse its inode.
                empty = opened.enter_context(closing(private_files.open_child_folder(parent, name)))
                if private_files.list_entries(empty):
                    raise _invalid_destination()

        temporary = Path(private_files.make_temporary_folder(folder=destination.parent, prefix=prefix))
        staged = private_files.stat_entry(parent, temporary.name)
        try:
            staging = opened.enter_context(closing(private_files.open_child_folder(parent, temporary.name)))
            private_files.set_private(staging, mode=0o700)

            def publish(root=None):
                with _destination_checks():
                    with open_directory(destination.parent) as checked:
                        if not os.path.samestat(staged, private_files.stat_entry(checked, temporary.name)):
                            raise _invalid_destination()
                    if original is not None:
                        if private_files.list_entries(empty):
                            raise _invalid_destination()
                        current = private_files.stat_entry(parent, name)
                        if not os.path.samestat(original, current) or original.st_mode != current.st_mode:
                            raise _invalid_destination()
                        # There is no atomic identity-checked rmdir. A last-instant swap of
                        # two empty directories is indistinguishable, but rmdir refuses files
                        # and populated directories. Never move the old directory aside.
                        private_files.remove_folder(parent, name)
                    elif _entry(parent, name) is not None:
                        raise _invalid_destination()
                try:
                    if root is None:
                        _publish_restore(parent, temporary.name, name)
                    else:
                        _publish_restore(parent, root, name, source_folder=staging)
                except DomainError:
                    raise
                except BaseException as error:
                    if original is not None:
                        _recreate_empty(parent, name, original, staging, error)
                    raise
                private_files.sync_folder(parent)

            yield temporary, publish
        except BaseException as error:
            try:
                current = _entry(parent, temporary.name)
                if current is not None and os.path.samestat(staged, current):
                    installation_parts.empty_tree(temporary)
                    private_files.remove_tree(parent, temporary.name)
            except Exception:
                error.add_note("Could not clean up the private restore staging directory.")
            raise


@contextmanager
def _restore_staging(destination):
    """Stage beside the destination and publish only over a name we know is vacant."""
    with _restore_publication(destination, ".restore-") as (temporary, publish):
        yield temporary
        publish()


def _created_utc(value):
    try:
        created = datetime.fromisoformat(value)
        if created.utcoffset() is None:
            raise ValueError
        return created.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise DomainError("invalid_backup", "Backup creation time requires a valid timestamp with an offset",
                          details={"reason": "invalid_created_at"}) from None


def _snapshot_parts(database):
    parts = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = database.with_name(database.name + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        parts[path] = (info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return parts


def _verification_copy(database, checksum, folder):
    """Even a read-only SQLite open can create WAL files or update shared memory.

    Keep SQLite off the sealed generation. Copy any journals with the main file so every
    reader sees the same committed data. Once inventoried, a lost part is a failed copy.
    """
    parts = _snapshot_parts(database)
    if database not in parts or any(not stat.S_ISREG(info[0]) for info in parts.values()):
        raise DomainError("invalid_backup", "Backup database components must be ordinary files")
    try:
        private_files.set_private(folder, mode=0o700)
        for original in parts:
            digest = _digest(original)
            if original == database and digest != checksum:
                raise DomainError("invalid_backup", "Snapshot checksum does not match")
            with os.fdopen(private_files.open_read(original.parent, original.name, nonblock=True), "rb") as source:
                with os.fdopen(private_files.create_file(folder, original.name), "wb") as target:
                    shutil.copyfileobj(source, target)
            if _digest(folder / original.name) != digest:
                raise DomainError("storage_error", "Backup verification copy differs from its source")
        if _snapshot_parts(database) != parts:
            raise DomainError("storage_error", "Backup database changed during verification copy")
    except (OSError, PrivateFileError, ValueError, TypeError) as exc:
        raise DomainError("storage_error", "Backup database could not be copied for verification") from exc
    return folder / database.name


@contextmanager
def _private_snapshot(directory, checksum):
    """Keep post-verification SQLite reads and their side effects on a private copy."""
    with private_files.temporary_folder(prefix="qorqut-backup-read-") as folder:
        yield _verification_copy(directory / "state.sqlite3", checksum, Path(folder))


def _excluded_reason(error):
    """A code for the log line, never a path, content or error text."""
    if isinstance(error, DomainError):
        return "invalid_created_at" if (error.details or {}).get("reason") == "invalid_created_at" else error.code
    code = getattr(error, "code", None)
    return code if isinstance(code, str) else type(error).__name__


def _invalid_generation():
    return DomainError("invalid_backup", "Backup generation failed manifest, database, or authored-file verification")


class BackupStore:
    def __init__(self, database, paths, destination=None, *, extensions, clock=utc_now, full=False):
        """``extensions`` is the running selection, the one ``database`` was opened with; each generation is composed
        with it and with that generation's own record of extension tables (``snapshot_database``). ``full`` is set for
        the generation inside a full backup, which also holds the project code. It is not yet a backup, so
        ``FullRecoveryStore`` records it as complete, not this store."""
        self.database, self.paths, self.root = database, paths, paths.operations
        self.extensions, self.full = extensions, full
        self.private = paths.runtime / "backups"
        self.destination = Path(destination).absolute() if destination else self.private
        if any(path.is_symlink() for path in (self.destination, *self.destination.parents)):
            raise DomainError("invalid_configuration", "Backup destination cannot cross symbolic links")
        if self.destination.is_relative_to(self.root) and not self.destination.is_relative_to(self.private):
            raise DomainError("invalid_configuration", "Local backups must stay in the private runtime backups tree")
        self.clock = clock
        # A restore in place runs when the folder is lost, so there is nothing yet that a path could be checked against.
        located = registered_path(self.root, database.path) if self.root.exists() else Path(database.path)
        self.database_relative = located.relative_to(self.root).as_posix()
        self.context = ContextRecovery(paths.context, paths.context_runtime, paths.operations)

    def _remember(self, generation, state, *, metadata=None, error=None, path=None):
        """``path`` is where the backup is kept, when that is not this store's own folder.

        Every failed backup gets its record here, so this is where an ``error`` for lack of space gets the sentence the
        owner reads; the caller raises that same ``error``, with its causes already set."""
        if error is not None and _out_of_space(error):
            error.details = freeze({**(plain(error.details) if error.details is not None else {}),
                                    "owner_message": installation_parts.DISK_FULL})
        with self.database.transaction() as uow:
            repo, now = uow.repository("backup_runs"), self.clock()
            old = repo.get(generation)
            values = {"path": str(path or self.destination / generation), "state": state,
                "schema_version": (metadata or {}).get("database", {}).get("schema_version", self.database.assembly.target.version),
                "checksum": (metadata or {}).get("database", {}).get("checksum"),
                "manifest_json": metadata or {}, "error_json": error.to_dict() if error else None, "updated_at": now}
            if old:
                repo.update(generation, values, expected_revision=old["revision"])
            else:
                repo.insert({"id": generation, "created_at": now, **values})

    def _record_failure(self, generation, error, copy, path=None):
        """Remove the unfinished ``copy``, then record the failure: on a full disk the removal is what makes room for the
        row. ``error`` stays the failure the caller reads; what else goes wrong is a note on it."""
        try:
            if copy is not None and copy.exists():
                shutil.rmtree(copy)
        except OSError:
            error.add_note("Could not remove the unfinished backup copy.")
        try:
            self._remember(generation, "failed", error=error, path=path)
        except Exception:
            error.add_note("Could not record the failed backup.")

    def remember_sealed(self, generation, metadata):
        """The row of a verified generation whose process ended between sealing it and writing the row."""
        with self.database.read() as uow:
            row = uow.repository("backup_runs").get(generation)
        if row is None or row["state"] != "complete":
            self._remember(generation, "complete", metadata=metadata)

    def create(self, generation_id, *, barrier, check=lambda: None, timeout=60):
        """Save one generation: the operational database, authored files, the Context pair and the rest of the
        installation (``installation_parts``), all under ``barrier``. An installation that a start could not open is
        refused (``check_start``).

        ``barrier`` is the actual ``RecoveryBarrierProof`` yielded by the installation's quiescence. It is checked
        first of all, before any file or database effect (so an ended, foreign or substitute proof leaves the
        generation and ``backup_runs`` untouched, also for an already sealed generation), then again around the
        capture, by the Context capture around its own copy, after every component is captured and immediately
        before a complete generation is sealed; a proof that stops or covers another database mid-capture fails
        the generation. An already sealed generation is only re-verified, under the same proof.
        """
        generation_id = _identity(generation_id)
        proof = self.context.barrier(barrier, self.database)
        proof.verify_active()
        destination = self.destination / generation_id
        if destination.exists():
            metadata = self.verify(generation_id)
            if not self.full:
                self._remember(generation_id, "complete", metadata=metadata)
            return metadata
        private_files.make_private_folders(self.destination)
        private_files.set_private(self.destination, mode=0o700)
        temporary = None
        try:
            temporary = Path(private_files.make_temporary_folder(folder=self.destination, prefix=".incomplete-"))
            check()
            proof.verify_active()
            check_start(self.paths, self.database, self.extensions)
            db = self.database.backup(temporary / "state.sqlite3", timeout=timeout)
            context = self.context.capture(temporary / CAPTURE_DIRECTORY, proof)
            source = authored_inventory(temporary / "state.sqlite3", self.paths)
            _capture_authored(source, temporary / "authored", check)
            if authored_inventory(temporary / "state.sqlite3", self.paths).fingerprint != source.fingerprint:
                raise DomainError("backup_incomplete", "Authored sources changed during capture", retryable=True,
                                  details={"owner_message": installation_parts.SOMETHING_CHANGED})
            connection = snapshot_connection(temporary / "state.sqlite3")
            try:
                projects = ["operations/" + item["root"] for item in project_entries(connection, self.paths)]
            finally:
                connection.close()
            installation = installation_parts.capture(self.paths, self.database, temporary / installation_parts.FOLDER,
                                                      projects, check, full=self.full)
            exports = build_exports(temporary / "state.sqlite3", self.paths)
            proof.verify_active()
            metadata = {
                "schema_version": 3,
                "generation_id": generation_id,
                "state": "complete",
                "created_at": self.clock(),
                "source_root": str(self.root),
                "database_relative_path": self.database_relative,
                "product": {"release": app_version(), "agentic": package_version("qorqut-agentic")},
                "database": {key: value for key, value in db.items() if key != "path"},
                "authored": {"fingerprint": source.fingerprint,
                             "archive_sha256": _digest(temporary / "authored/sources.tar"),
                             "files": len(source.data["files"]),
                             "folders": _authored_folders(source),
                             "artifact_digests": list(source.data["artifact_digests"])},
                "exports": {"schema_version": 1, "fingerprint": exports.fingerprint, "record_counts": exports.counts},
                "context": context,
                **installation,
            }
            atomic_write(temporary / "generation.json", canonical_bytes(metadata) + b"\n")
            self._verify_directory(temporary, generation_id)
            check()
            proof.verify_active()
            os.rename(temporary, destination)
            _fsync_directory(self.destination)
            metadata = installation_parts.described(metadata)
            if not self.full:
                self._remember(generation_id, "complete", metadata=metadata)
            return metadata
        except DomainError as exc:
            copy, temporary = temporary, None
            self._record_failure(generation_id, exc, copy)
            raise
        except (OSError, ValueError) as exc:
            error = DomainError("backup_incomplete", "Private backup could not be completed")
            error.__cause__ = exc
            copy, temporary = temporary, None
            self._record_failure(generation_id, error, copy)
            raise error
        finally:
            if temporary is not None and temporary.exists():
                shutil.rmtree(temporary)

    def _verify_directory(self, directory, generation_id):
        if directory.is_symlink():
            raise DomainError("invalid_backup", "Backup generation cannot be a symbolic link")
        try:
            metadata_path = directory / "generation.json"
            if metadata_path.is_symlink():
                raise _invalid_generation()
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if (not isinstance(metadata, dict) or metadata.get("schema_version") not in (2, 3)
                    or metadata.get("state") != "complete" or metadata.get("source_root") != str(self.root)):
                raise _invalid_generation()
            if metadata.get("generation_id") != generation_id:
                raise DomainError("invalid_backup", "Backup directory does not match its generation")
            created = _created_utc(metadata.get("created_at"))
            saved, files = metadata.get("database"), metadata.get("authored")
            if (metadata.get("database_relative_path") != self.database_relative or "context" not in metadata
                    or not isinstance(saved, dict) or not isinstance(files, dict)):
                raise _invalid_generation()
            with private_files.temporary_folder(prefix="qorqut-backup-verify-") as folder:
                database = _verification_copy(directory / "state.sqlite3", saved.get("checksum"), Path(folder))
                db = snapshot_database(self.database, self.extensions, database).validate_snapshot(database)
                if db != {key: saved.get(key) for key in ("schema_version", "record_counts")}:
                    raise _invalid_generation()
                # The snapshot reader reports a linked manifest as a generic ValueError.
                source = directory / "authored"
                if source.is_symlink() or (source / "manifest.json").is_symlink():
                    raise _invalid_generation()
                authored = verify_snapshot(source)
                if (authored.fingerprint != files.get("fingerprint") or authored.root != self.root
                        or _digest(directory / "authored/sources.tar") != files.get("archive_sha256")):
                    raise _invalid_generation()
                folder_modes(files.get("folders", ()), [item["path"] for item in authored.data["files"]])
                require_target_projects(authored, database, self.paths)
            context = metadata["context"]
        except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as exc:
            raise _invalid_generation() from exc
        # The Context pair is a required component: a missing, altered or foreign capture makes the generation invalid.
        self.context.verify(directory / CAPTURE_DIRECTORY, context)
        if metadata["schema_version"] == 3:
            self._installation(directory, metadata)
        return installation_parts.described(metadata), created

    def _installation(self, directory, metadata):
        if any(key not in metadata
               for key in ("product", "installation", "contents", "left_out", "not_recognised", "not_saved",
                           "working")):
            raise _invalid_generation()
        try:
            return installation_parts.verify(directory / installation_parts.FOLDER, metadata["installation"],
                                             _verification_copy)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError) as exc:
            raise _invalid_generation() from exc

    def verify(self, generation_id):
        directory = self.destination / _identity(generation_id)
        result, _ = self._verify_directory(directory, generation_id)
        return result

    def restore(self, generation_id, destination):
        """Rehearse into an empty folder; retain original bindings and close both gates.

        The Context pair is restored last, at its final locations under ``destination`` (its ownership markers
        name the paths it is restored to), after the operational rehearsal is in place. Until it has passed the
        library's ownership and event-integrity checks, ``.runtime/restore-incomplete.json`` marks the rehearsal
        incomplete; a failure leaves that marker and the Context restore journal and starts nothing.
        """
        metadata = self.verify(generation_id)
        destination = Path(destination).absolute()
        if (not destination.name or ".." in destination.parts
                or _inside(destination, self.root) or _inside(self.root, destination)):
            raise _invalid_destination()
        result, modes = self._rebuild(generation_id, metadata, destination)
        return {**result, "kept_private": set_folder_modes(destination, modes),
                "whatsapp_closed": (installation_parts.closed_notice(installation_parts.closed_file(destination))
                                    if installation_parts.choices_lost(metadata["not_saved"]) else None)}

    def restore_in_place(self, generation_id, prepare):
        """Rebuild the lost operations folder at its own path, closed. Only for the restore command (``storage.restore``),
        which finishes it. ``prepare(folder)`` runs before the folder gets its name. Returns the result and the recorded
        rights of the folders, which are not set yet: parts of the installation are still to be moved out of it."""
        return self._rebuild(generation_id, self.verify(generation_id), self.root, prepare)

    def _rebuild(self, generation_id, metadata, destination, prepare=lambda folder: None):
        directory = self.destination / generation_id
        with _restore_staging(destination) as temporary:
            authored = restore_snapshot(directory / "authored", temporary)
            modes = folder_modes(metadata["authored"].get("folders", ()), [item["path"] for item in authored.data["files"]])
            checksum = metadata["database"]["checksum"]
            with _private_snapshot(directory, checksum) as snapshot:
                saved = snapshot_database(self.database, self.extensions, snapshot)
                restored = saved.restore(snapshot, registered_path(temporary, self.database_relative),
                                         expected_checksum=checksum)
                with closing(restored), restored.transaction() as uow:
                    repo, row = uow.repository("maintenance_state"), uow.repository("maintenance_state").get("service")
                    values = {"state": "closed", "message": REHEARSAL_MESSAGE}
                    if row:
                        repo.update("service", values, expected_revision=row["revision"])
                    else:
                        repo.insert({"id": "service", **values})
                parity = saved.validate_snapshot(restored.path)
            expected = dict(metadata["database"]["record_counts"])
            expected["maintenance_state"] = max(1, expected["maintenance_state"])
            if parity["record_counts"] != expected:
                raise DomainError("invalid_restore", "Restored operational row counts differ from the saved snapshot")
            if metadata["schema_version"] == 3:
                parts = installation_parts.place(directory / installation_parts.FOLDER,
                                                 self._installation(directory, metadata), temporary)
                # Both may record a folder: it gets no right that one of the two records lacks.
                modes.update({path: mode & modes.get(path, mode) for path, mode in parts.items()})
                installation_parts.keep_closed(temporary, metadata["not_saved"])
            marker = self.context.mark_incomplete(temporary, generation_id)
            original = self.context.marker_identity(marker)
            prepare(temporary)
        context = self.context.restore(directory / CAPTURE_DIRECTORY, metadata["context"], destination,
                                       marker=destination / marker.relative_to(temporary), original=original)
        return {"generation_id": generation_id, "destination": str(destination), "database": str(destination / self.database_relative),
                "state": "closed", "record_counts": parity["record_counts"], "authored_files": metadata["authored"]["files"],
                "context": context, "activation_root": str(self.root),
                **{key: metadata[key] for key in ("complete", "contents", "left_out", "not_recognised", "not_saved", "working")}}, modes

    def prune(self, *, daily=7, weekly=4):
        if type(daily) is not int or type(weekly) is not int or daily < 1 or weekly < 1:
            raise ValueError("Retention must preserve daily and weekly generations")
        paths = list(self.destination.iterdir()) if self.destination.exists() else []
        candidates = []
        for path in paths:
            try:
                _identity(path.name)
            except DomainError:
                # Unrelated names and incomplete stages are never candidates or safe diagnostics.
                continue
            try:
                metadata, created = self._verify_directory(path, path.name)
            except Exception as error:  # noqa: BLE001 - a generation that is not verified now is kept
                # Leaving a generation out can only keep more of the others: nothing that a full pass keeps is removed.
                LOGGER.warning("backup_prune_excluded generation=%s reason=%s", path.name, _excluded_reason(error))
                continue
            candidates.append((created, path.name, metadata["schema_version"]))
        keep = set()
        # Each format version is kept on its own, so an incomplete backup never pushes out a complete one.
        for version in {item[2] for item in candidates}:
            dates, weeks = set(), set()
            for created, identity, _ in sorted((item for item in candidates if item[2] == version), reverse=True):
                date, week = created.date(), created.isocalendar()[:2]
                if date not in dates and len(dates) < daily:
                    dates.add(date)
                    keep.add(identity)
                if week not in weeks and len(weeks) < weekly:
                    weeks.add(week)
                    keep.add(identity)
        removed = []
        for _, identity, _ in candidates:
            if identity not in keep:
                shutil.rmtree(self.destination / identity)
                self._remember(identity, "expired")
                removed.append(identity)
        if removed:
            _fsync_directory(self.destination)
        return sorted(removed)
