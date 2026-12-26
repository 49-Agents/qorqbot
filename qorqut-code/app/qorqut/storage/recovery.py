from collections import defaultdict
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

from qorqut_context.integration.recovery import CAPTURE_DIRECTORY, ContextRecovery
from qorqut_operations.contracts import DomainError, canonical_bytes, freeze, plain, utc_now
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.paths import registered_path
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.storage.safe_io import TEMPORARY_PREFIXES, atomic_write, directory as open_directory
from qorqut_system import platform, private_files
from qorqut_system.errors import PrivateFileError

from qorqut.catalog.packages import content_hash, files_digest
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import RECORD_OWNER, recorded
from qorqut.composition.locations import document_root, project_root
from qorqut.extension_registry import app_version
from qorqut.migration.authority import AuthorityError
from qorqut.migration.snapshots import (SourceManifest, _digest, _fsync_directory, folder_modes, restore_snapshot,
                                        set_folder_modes, verify_snapshot)
from qorqut.service.changes import ChangeFeed

from . import installation_parts
from .exports import build_exports, snapshot_connection
from .maintenance_gate import REHEARSAL_MESSAGE
from .start_check import check_start

LOGGER = logging.getLogger(__name__)
ROOT_AUTHORED = ("CLAUDE.md", "README.md", ".gitignore", ".gitattributes", "context", "files", "agents", "learnings", "routines")
SKIP_DIRECTORIES = frozenset({".git", ".qorqut", ".bazarlyk", ".runtime", ".contextbase", "__pycache__", ".pytest_cache",
                              "node_modules", ".venv", "venv", "exports"})
# Left out at the top of a project: ``browser`` holds a live profile with sign-ins, ``code`` the source checkouts.
PRIVATE_PROJECT_DIRECTORIES = frozenset({"browser", "code"})


def _out_of_space(error):
    while error is not None:
        if (isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT) or isinstance(error, sqlite3.Error)
                and (getattr(error, "sqlite_errorcode", None) or 0) & 0xff == sqlite3.SQLITE_FULL):
            return True
        error = error.__cause__
    return False


def require_uuid(value, what):
    try:
        if str(UUID(value)) == value:
            return value
    except (TypeError, AttributeError, ValueError):
        pass
    raise DomainError("validation_error", what + " requires a canonical UUID")


def _identity(value):
    return require_uuid(value, "Backup generation")


def _incomplete(message, **details):
    return DomainError("backup_incomplete", message, details={**details, "parts": [installation_parts.owner_name("documents")]})


def _session_link(path):
    """The link ``agents/<type>/sessions/<name>`` to ``agents/<uuid>``, which is saved on its own."""
    sessions = path.parent
    agents = sessions.parent.parent
    return (sessions.name == "sessions" and agents.name == "agents"
            and Path(os.path.realpath(path)).parent == Path(os.path.realpath(agents)))


def _unreadable(root, error):
    """``os.walk`` passes over a folder it cannot list; a backup without that folder's files is not complete."""
    if isinstance(error, FileNotFoundError):
        return  # removed since its parent was listed: it has no files to save
    path = installation_parts.shown(Path(error.filename).relative_to(root).as_posix())
    raise _incomplete(f"Authored backup source folder cannot be read: {path}", path=path) from error


def _walk(path, root=None, *, skip=SKIP_DIRECTORIES, top_skip=frozenset()):
    """``skip`` counts at every level, ``top_skip`` at the first. An error names a folder as it lies below ``root``,
    or below ``path`` without one."""
    if path.is_symlink():
        raise _incomplete("Authored backup sources cannot be symbolic links")
    if not path.exists():
        return
    if path.is_file():
        yield path
        return
    if not path.is_dir():
        raise _incomplete("Authored backup source is not an ordinary file or directory")
    skipped = skip | top_skip
    for parent, folders, names in os.walk(path, onerror=partial(_unreadable, root or path)):
        folders[:] = sorted(set(folders) - skipped)
        skipped = skip
        for child in (Path(parent, name) for name in folders + sorted(names)):
            if child.is_symlink():
                if _session_link(child):
                    continue
            elif child.is_dir():
                continue
            elif child.is_file():
                if not child.name.startswith(TEMPORARY_PREFIXES):
                    yield child
                continue
            raise _incomplete("Authored backup sources contain a link or special file")


def project_entries(connection, instance):
    return [{"slug": row["slug"], "root": project_root(instance, row).relative_to(instance.operations).as_posix()}
            for row in connection.execute("SELECT * FROM projects ORDER BY id")]


def _snapshot_projects(database, instance):
    with closing(snapshot_connection(database)) as connection:
        return project_entries(connection, instance)


def require_target_projects(manifest, database_path, instance):
    if list(map(dict, manifest.data["projects"])) != _snapshot_projects(database_path, instance):
        raise AuthorityError("snapshot_invalid",
                             "The authored projects differ from the captured database and the instance layout")


def _title(row):
    title = json.loads(row["metadata_json"] or "{}").get("title")
    return isinstance(title, str) and title.strip() or PurePosixPath(row["path"]).name


def _differs(rows):
    title, more = _title(rows[0]), len(rows) - 1
    which, them = (("differ from the versions", "each of them") if more else ("differs from the version", "it"))
    return (f'No backup can be made, because the document "{title}" {f"and {more} more " if more else ""}{which} that Qorqbot '
            f"saved. Open {them} in Qorqbot, check it, make a small change and save it. Then the next backup can be made.")


def authored_inventory(snapshot, instance, *, skip_external_workers=False, original=None, changed=None):
    """``original`` is the root that the stored paths name, when ``instance`` is a copy. Documents with other content are added
    by title to the list ``changed``; without one they refuse the inventory."""
    root, paths = instance.operations, set()
    original = original or root

    def located(value):
        value = Path(value)
        return registered_path(root, value.relative_to(original) if value.is_relative_to(original) else value)

    with closing(snapshot_connection(snapshot)) as connection:
        select = connection.execute
        if select("SELECT 1 FROM resource_claims LIMIT 1").fetchone():
            raise DomainError("backup_incomplete", "Finish or recover claimed file applications before backing up",
                              retryable=True, details={"owner_message": installation_parts.CHANGE_NOT_FINISHED})
        projects = {row["id"]: decode_row(row) for row in select("SELECT * FROM projects ORDER BY id")}
        parents = {project.get("parent_id") for project in projects.values()}
        for project in projects.values():
            folder = project_root(instance, project)
            if not folder.is_dir():
                raise _incomplete("Registered project data folder is missing")
            # Subprojects are walked on their own, with their own private folders left out.
            paths.update(_walk(folder, root, top_skip=PRIVATE_PROJECT_DIRECTORIES | (
                {"subprojects"} if project["id"] in parents else frozenset())))
        for name in (*ROOT_AUTHORED, "notes", ".runtime/browser-session.key", ".runtime/maintenance", ".env"):
            # The Context is saved as a component of its own, wherever its checkout lies.
            paths.update(path for path in _walk(registered_path(root, name), root) if not path.is_relative_to(instance.context))
        differing = []
        for row in select("SELECT * FROM documents ORDER BY id"):
            project = None if row["project_id"] is None else projects[row["project_id"]]
            path = registered_path(root, document_root(instance, project, row["path"]) / row["path"])
            if row["availability"] != "ready" or not row["content_hash"] or not path.is_file():
                raise _incomplete("Registered document bytes do not match the database snapshot", document_id=row["id"])
            if _digest(path) != row["content_hash"].removeprefix("sha256:"):
                differing.append(row)
            paths.add(path)
        if changed is not None:
            changed += map(_title, differing)
        elif differing:
            raise DomainError("backup_incomplete", "Registered document bytes do not match the database snapshot",
                              details={"document_id": differing[0]["id"], "owner_message": _differs(differing)})
        artifacts = []
        for row in select("SELECT * FROM artifacts ORDER BY kind, artifact_id, version"):
            folder = located(row["stored_path"])
            if not folder.is_relative_to(instance.runtime / "artifacts") or not folder.is_dir():
                raise _incomplete("Published artifact directory is missing or outside its store")
            files = list(_walk(folder, root, skip=frozenset()))
            if files_digest({path.relative_to(folder).as_posix(): path.read_bytes() for path in files}) != row["digest"]:
                raise _incomplete("Published artifact bytes no longer match their pinned digest")
            paths.update(files)
            artifacts.append({key: row[key] for key in ("kind", "artifact_id", "version", "digest")})
        for row in map(decode_row, select("SELECT * FROM machine_registrations ORDER BY id")):
            workspace = Path(row["workspace"])
            # A worker without a credential, outside the operations folder, has a scratch folder of its own.
            if (skip_external_workers and not row["credential_id"] and workspace.is_absolute()
                    and not workspace.is_relative_to(original)):
                continue
            workspace = located(workspace)
            for name, expected in row["projection_json"].get("files", {}).items():
                path = registered_path(root, registered_path(workspace, name))
                if not path.is_file() or content_hash(path.read_bytes()) != expected:
                    raise _incomplete("Prepared bootstrap bytes differ from their registration", registration_id=row["id"],
                                      file=name)
                paths.add(path)
            if row["credential_id"]:
                credential = select("SELECT token_hash FROM credentials WHERE id=?", (row["credential_id"],)).fetchone()
                path = registered_path(root, workspace / ".qorqut/credential")
                if (not credential or not path.is_file()
                        or hashlib.sha256(path.read_bytes().strip()).hexdigest() != credential["token_hash"]):
                    raise _incomplete("Prepared credential bytes differ from their registration")
                paths.add(path)
        files = []
        for path in sorted(paths):
            before, digest, after = path.stat(), _digest(path), path.stat()
            if any(getattr(before, name) != getattr(after, name) for name in ("st_size", "st_mtime_ns", "st_ino")):
                raise _source_changed("Authored source changed while being captured")
            files.append({"path": path.relative_to(root).as_posix(), "size": before.st_size,
                          "mode": stat.S_IMODE(before.st_mode) & 0o777, "sha256": digest})
        return SourceManifest({"schema_version": 1, "importer_version": "1", "source_root": str(root),
                               "projects": project_entries(connection, instance), "files": files, "artifact_digests": artifacts})


def _source_changed(message):
    return DomainError("backup_incomplete", message, retryable=True,
                       details={"owner_message": installation_parts.SOMETHING_CHANGED})


def _capture_authored(manifest, destination, check):
    destination.mkdir(mode=0o700)
    atomic_write(destination / "manifest.json", canonical_bytes(manifest.data) + b"\n")
    with (destination / "sources.tar").open("xb") as stream:
        private_files.set_private(stream.name)
        with tarfile.open(fileobj=stream, mode="w:", format=tarfile.PAX_FORMAT) as archive:
            for item in manifest.data["files"]:
                check()
                info = tarfile.TarInfo(item["path"])
                info.size, info.mode = item["size"], item["mode"]
                with registered_path(manifest.root, item["path"]).open("rb") as source:
                    archive.addfile(info, source)
        stream.flush()
        os.fsync(stream.fileno())
    verify_snapshot(destination)
    _fsync_directory(destination)


def snapshot_database(database, extensions, snapshot):
    """Composed from the saved store's own record of extension tables; ``database`` itself where that comes to the same."""
    try:
        with closing(snapshot_connection(snapshot)) as connection:
            connection.row_factory = None  # ``recorded`` gets plain tuples
            tables = recorded(connection)
    except sqlite3.Error as error:
        raise DomainError("invalid_backup", "Snapshot cannot be read") from error
    except DomainError as error:
        if error.code != "invalid_database":
            raise
        raise DomainError("invalid_backup", error.message) from error
    if tables or RECORD_OWNER in database.assembly.owners:
        assembly = host_assembly(ChangeFeed(), extensions, tables=tables)
        if assembly.target != database.assembly.target:
            return Database(Path(snapshot).resolve(strict=True), assembly=assembly, busy_timeout=database.busy_timeout)
    return database


def _invalid_destination():
    return DomainError("invalid_restore", "Restore rehearsal requires an empty, separate directory")


def _entry(parent, name):
    try:
        return private_files.stat_entry(parent, name)
    except FileNotFoundError:
        return None


@contextmanager
def _destination_checks():
    try:
        yield
    except DomainError as error:
        if error.code != "forbidden":
            raise
    except PrivateFileError:
        pass
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENOTEMPTY, errno.EEXIST):
            raise
    else:
        return
    raise _invalid_destination() from None


def _install(parent, name, folder, source, **options):
    """Never over anything that is there."""
    for retry in (True, False):  # a transient sharing violation is tried again once
        try:
            return private_files.rename_entry_exclusive(folder, source, name, **options)
        except OSError as error:
            if isinstance(error, FileExistsError) or error.errno == errno.ENOTEMPTY:
                raise _invalid_destination() from None
            if not isinstance(error, PermissionError):
                raise
            try:
                if _entry(parent, name) is not None:
                    raise _invalid_destination() from None
            except (OSError, PrivateFileError):
                error.add_note("Could not check the restore destination after publication failed.")
                retry = False
            if not retry:
                raise


def _recreate_empty(parent, name, original, staging, error):
    try:
        if _entry(parent, name) is not None:
            error.add_note("Could not recreate the empty restore directory because its name is occupied.")
        elif platform.family() == "windows":
            # Windows sets the private access list by path after mkdir: do that inside the private stage.
            private_files.make_folder(staging, ".restore-empty")
            private_files.rename_entry_exclusive(staging, ".restore-empty", name, target_folder=parent)
        else:
            private_files.make_folder(parent, name, mode=private_files.mode_of(original, mask=0o700))
    except Exception:
        error.add_note("Could not recreate the empty restore directory after publication failed.")


@contextmanager
def _restore_publication(destination, prefix):
    """Yields ``(new folder beside destination, publish)``. ``publish()`` gives the folder the destination's name,
    ``publish(entry)`` an entry in it; then the caller removes the folder."""
    name = destination.name
    with ExitStack() as opened:
        def held(folder):
            return opened.enter_context(closing(folder))

        with _destination_checks():
            with open_directory(destination.parent, create=True) as checked:
                parent = held(private_files.duplicate_folder(checked))
            original = _entry(parent, name)
            if original is not None:
                if not stat.S_ISDIR(original.st_mode):
                    raise _invalid_destination()
                empty = held(private_files.open_child_folder(parent, name))  # open to the end, so that its inode is not reused
                if private_files.list_entries(empty):
                    raise _invalid_destination()
        temporary = Path(private_files.make_temporary_folder(folder=destination.parent, prefix=prefix))
        staged = private_files.stat_entry(parent, temporary.name)

        def publish(entry=None):
            with _destination_checks():
                with open_directory(destination.parent) as checked:
                    if not os.path.samestat(staged, private_files.stat_entry(checked, temporary.name)):
                        raise _invalid_destination()
                current = _entry(parent, name)
                if original is None:
                    if current is not None:
                        raise _invalid_destination()
                elif (private_files.list_entries(empty) or current is None or not os.path.samestat(original, current)
                        or original.st_mode != current.st_mode):
                    raise _invalid_destination()
                else:
                    private_files.remove_folder(parent, name)  # refuses a folder that is not empty
            try:
                if entry is None:
                    _install(parent, name, parent, temporary.name)
                else:
                    _install(parent, name, staging, entry, target_folder=parent)
            except DomainError:
                raise
            except BaseException as error:
                if original is not None:
                    _recreate_empty(parent, name, original, staging, error)
                raise
            private_files.sync_folder(parent)

        try:
            staging = held(private_files.open_child_folder(parent, temporary.name))
            private_files.set_private(staging, mode=0o700)
            yield temporary, publish
        except BaseException as error:
            try:
                left = _entry(parent, temporary.name)
                if left is not None and os.path.samestat(staged, left):
                    installation_parts.empty_tree(temporary)
                    private_files.remove_tree(parent, temporary.name)
            except Exception:
                error.add_note("Could not clean up the private restore staging directory.")
            raise


@contextmanager
def _restore_staging(destination):
    with _restore_publication(destination, ".restore-") as (temporary, publish):
        yield temporary
        publish()


def _snapshot_parts(database):
    parts = {}
    for path in (database.with_name(database.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        parts[path] = info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    return parts


def _verification_copy(database, checksum, folder):
    """Even a read-only open can write beside a store."""
    parts = _snapshot_parts(database)
    if database not in parts or not all(stat.S_ISREG(mode) for mode, *_ in parts.values()):
        raise DomainError("invalid_backup", "Backup database components must be ordinary files")
    try:
        private_files.set_private(folder, mode=0o700)
        for path in parts:
            digest, copy = _digest(path), folder / path.name
            if path == database and digest != checksum:
                raise DomainError("invalid_backup", "Snapshot checksum does not match")
            with (os.fdopen(private_files.open_read(path.parent, path.name, nonblock=True), "rb") as source,
                  os.fdopen(private_files.create_file(folder, path.name), "wb") as target):
                shutil.copyfileobj(source, target)
            if _digest(copy) != digest:
                raise DomainError("storage_error", "Backup verification copy differs from its source")
        if _snapshot_parts(database) != parts:
            raise DomainError("storage_error", "Backup database changed during verification copy")
    except (OSError, PrivateFileError, ValueError, TypeError) as error:
        raise DomainError("storage_error", "Backup database could not be copied for verification") from error
    return folder / database.name


@contextmanager
def _private_snapshot(directory, checksum):
    with private_files.temporary_folder(prefix="qorqut-backup-read-") as folder:
        yield _verification_copy(directory / "state.sqlite3", checksum, Path(folder))


def authored_modes(metadata, manifest):
    return folder_modes(metadata["authored"].get("folders", ()), [item["path"] for item in manifest.data["files"]])


def close_gate(database, message):
    """Also closes ``database``: its files must not stay open while its folder is renamed."""
    try:
        with database.transaction() as uow:
            gate, closed = uow.repository("maintenance_state"), {"state": "closed", "message": message}
            if row := gate.get("service"):
                gate.update("service", closed, expected_revision=row["revision"])
            else:
                gate.insert({"id": "service", **closed})
    except BaseException as error:
        try:
            database.close()
        except Exception:
            error.add_note("The restored database could not be closed.")
        raise
    database.close()


def restore_database(saved, snapshot, target, metadata, message):
    """The row counts, or ``None`` when they are not the saved ones."""
    restored = saved.restore(snapshot, target, expected_checksum=metadata["database"]["checksum"])
    close_gate(restored, message)
    counts, expected = saved.validate_snapshot(restored.path)["record_counts"], dict(metadata["database"]["record_counts"])
    expected["maintenance_state"] = max(1, expected["maintenance_state"])
    return counts if counts == expected else None


def place_parts(component, manifest, metadata, target, modes):
    for path, mode in installation_parts.place(component, manifest, target).items():
        modes[path] = mode & modes.get(path, mode)  # no right that one of the two records lacks
    installation_parts.keep_closed(target, metadata["not_saved"])


def finish_rehearsal(destination, result, modes):
    lost = installation_parts.choices_lost(result["not_saved"])
    return {**result, "kept_private": set_folder_modes(destination, modes), "whatsapp_closed": (
        installation_parts.closed_notice(installation_parts.closed_file(destination)) if lost else None)}


def block(metadata):
    return {key: metadata[key] for key in ("complete", "contents", "left_out", "not_recognised", "not_saved", "working")}


def as_failure(error):
    if isinstance(error, DomainError):
        return error
    failure = DomainError("backup_incomplete", "Private backup could not be completed")
    failure.__cause__ = error
    return failure


def keeps_some(daily, weekly):
    return all(type(count) is int and count > 0 for count in (daily, weekly))


def _invalid_generation():
    return DomainError("invalid_backup", "Backup generation failed manifest, database, or authored-file verification")


class BackupStore:
    """``full``: for the generation inside a full backup, which ``FullRecoveryStore`` records as complete."""

    def __init__(self, database, paths, destination=None, *, extensions, clock=utc_now, full=False):
        self.database, self.paths, self.root, self.extensions = database, paths, paths.operations, extensions
        self.clock, self.full, self.private = clock, full, paths.runtime / "backups"
        self.destination = Path(destination).absolute() if destination else self.private
        if any(path.is_symlink() for path in (self.destination, *self.destination.parents)):
            raise DomainError("invalid_configuration", "Backup destination cannot cross symbolic links")
        if self.destination.is_relative_to(self.root) and not self.destination.is_relative_to(self.private):
            raise DomainError("invalid_configuration", "Local backups must stay in the private runtime backups tree")
        # Before a restore in place the folder is lost, so there is nothing to check a path against.
        path = registered_path(self.root, database.path) if self.root.exists() else Path(database.path)
        self.database_relative = path.relative_to(self.root).as_posix()
        self.context = ContextRecovery(paths.context, paths.context_runtime, paths.operations)

    def _remember(self, generation, state, *, metadata=None, error=None, path=None):
        """Lack of space gets the owner's sentence here, on the ``error`` that the caller raises."""
        if error is not None and _out_of_space(error):
            details = {} if error.details is None else plain(error.details)
            error.details = freeze({**details, "owner_message": installation_parts.DISK_FULL})
        saved = (metadata or {}).get("database", {})
        with self.database.transaction() as uow:
            runs, now = uow.repository("backup_runs"), self.clock()
            row = runs.get(generation)
            values = {"path": str(path or self.destination / generation), "state": state,
                      "schema_version": saved.get("schema_version", self.database.assembly.target.version),
                      "checksum": saved.get("checksum"), "manifest_json": metadata or {},
                      "error_json": error.to_dict() if error else None, "updated_at": now}
            if row:
                runs.update(generation, values, expected_revision=row["revision"])
            else:
                runs.insert({"id": generation, "created_at": now, **values})

    def _record_failure(self, generation, error, copy, path=None):
        """The copy goes first, as that can make the room for the row."""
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
        with self.database.read() as uow:
            row = uow.repository("backup_runs").get(generation)
        if row is None or row["state"] != "complete":
            self._remember(generation, "complete", metadata=metadata)

    def create(self, generation_id, *, barrier, check=lambda: None, timeout=60):
        """``barrier`` is the proof that quiescence yielded; it is checked before any effect."""
        destination, temporary = self.destination / _identity(generation_id), None
        proof = self.context.barrier(barrier, self.database)
        proof.verify_active()

        def recorded_complete(metadata):
            if not self.full:
                self._remember(generation_id, "complete", metadata=metadata)
            return metadata

        if destination.exists():
            return recorded_complete(self.verify(generation_id))
        private_files.make_private_folders(self.destination)
        private_files.set_private(self.destination, mode=0o700)
        try:
            temporary = Path(private_files.make_temporary_folder(folder=self.destination, prefix=".incomplete-"))
            check()
            proof.verify_active()
            check_start(self.paths, self.database, self.extensions)
            metadata = self._capture(temporary, generation_id, proof, check, timeout)
            atomic_write(temporary / "generation.json", canonical_bytes(metadata) + b"\n")
            self._verify_directory(temporary, generation_id)
            check()
            proof.verify_active()
            os.rename(temporary, destination)
            _fsync_directory(self.destination)
            return recorded_complete(installation_parts.described(metadata))
        except (DomainError, OSError, ValueError) as error:
            failure, copy, temporary = as_failure(error), temporary, None
            self._record_failure(generation_id, failure, copy)
            raise failure
        finally:
            if temporary is not None and temporary.exists():
                shutil.rmtree(temporary)

    def _capture(self, folder, generation_id, proof, check, timeout):
        snapshot, authored = folder / "state.sqlite3", folder / "authored"
        database = self.database.backup(snapshot, timeout=timeout)
        context = self.context.capture(folder / CAPTURE_DIRECTORY, proof)
        source = authored_inventory(snapshot, self.paths)
        _capture_authored(source, authored, check)
        if authored_inventory(snapshot, self.paths).fingerprint != source.fingerprint:
            raise _source_changed("Authored sources changed during capture")
        projects = ["operations/" + project["root"] for project in _snapshot_projects(snapshot, self.paths)]
        installation = installation_parts.capture(self.paths, self.database, folder / installation_parts.FOLDER, projects, check,
                                                  full=self.full)
        exports = build_exports(snapshot, self.paths)
        proof.verify_active()
        folders = {parent for item in source.data["files"] for parent in PurePosixPath(item["path"]).parents if parent.parts}
        return {"schema_version": 3, "generation_id": generation_id, "state": "complete", "created_at": self.clock(),
                "source_root": str(self.root), "database_relative_path": self.database_relative,
                "product": {"release": app_version(), "agentic": package_version("qorqut-agentic")},
                "database": {key: value for key, value in database.items() if key != "path"},
                "authored": {"fingerprint": source.fingerprint, "archive_sha256": _digest(authored / "sources.tar"),
                             "files": len(source.data["files"]),
                             "folders": [{"path": path.as_posix(), "mode": private_files.mode_of((source.root / path).lstat())}
                                         for path in sorted(folders)],
                             "artifact_digests": list(source.data["artifact_digests"])},
                "exports": {"schema_version": 1, "fingerprint": exports.fingerprint, "record_counts": exports.counts},
                "context": context, **installation}

    def _verify_directory(self, directory, generation_id):
        """``(result, time of creation in UTC)``."""
        if directory.is_symlink():
            raise DomainError("invalid_backup", "Backup generation cannot be a symbolic link")
        try:
            path, authored = directory / "generation.json", directory / "authored"
            metadata = None if path.is_symlink() else json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(metadata, dict) or metadata.get("schema_version") not in (2, 3)
                    or metadata.get("state") != "complete" or metadata.get("source_root") != str(self.root)):
                raise _invalid_generation()
            if metadata.get("generation_id") != generation_id:
                raise DomainError("invalid_backup", "Backup directory does not match its generation")
            try:
                created = datetime.fromisoformat(metadata.get("created_at"))
                if created.utcoffset() is None:
                    raise ValueError
                created = created.astimezone(UTC)
            except (TypeError, ValueError, OverflowError):
                raise DomainError("invalid_backup", "Backup creation time requires a valid timestamp with an offset",
                                  details={"reason": "invalid_created_at"}) from None
            saved, files = metadata.get("database"), metadata.get("authored")
            if (metadata.get("database_relative_path") != self.database_relative or "context" not in metadata
                    or not isinstance(saved, dict) or not isinstance(files, dict)):
                raise _invalid_generation()
            with private_files.temporary_folder(prefix="qorqut-backup-verify-") as folder:
                database = _verification_copy(directory / "state.sqlite3", saved.get("checksum"), Path(folder))
                counted = snapshot_database(self.database, self.extensions, database).validate_snapshot(database)
                if (counted != {key: saved.get(key) for key in ("schema_version", "record_counts")}
                        or authored.is_symlink() or (authored / "manifest.json").is_symlink()):
                    raise _invalid_generation()
                manifest = verify_snapshot(authored)
                if (manifest.fingerprint != files.get("fingerprint") or manifest.root != self.root
                        or _digest(authored / "sources.tar") != files.get("archive_sha256")):
                    raise _invalid_generation()
                authored_modes(metadata, manifest)
                require_target_projects(manifest, database, self.paths)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as error:
            raise _invalid_generation() from error
        self.context.verify(directory / CAPTURE_DIRECTORY, metadata["context"])
        if metadata["schema_version"] == 3:
            self._installation(directory, metadata)
        return installation_parts.described(metadata), created

    def _installation(self, directory, metadata):
        if not metadata.keys() >= {"product", "installation", "contents", "left_out", "not_recognised", "not_saved", "working"}:
            raise _invalid_generation()
        try:
            return installation_parts.verify(directory / installation_parts.FOLDER, metadata["installation"], _verification_copy)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError) as error:
            raise _invalid_generation() from error

    def verify(self, generation_id):
        return self._verify_directory(self.destination / _identity(generation_id), generation_id)[0]

    def restore(self, generation_id, destination):
        metadata, destination = self.verify(generation_id), Path(destination).absolute()
        if (not destination.name or ".." in destination.parts or destination.is_relative_to(self.root)
                or self.root.is_relative_to(destination)):
            raise _invalid_destination()
        return finish_rehearsal(destination, *self._rebuild(generation_id, metadata, destination))

    def restore_in_place(self, generation_id, prepare):
        """``prepare(folder)`` runs before the folder gets its name. Returns ``(result, folder modes that are still to be set)``."""
        return self._rebuild(generation_id, self.verify(generation_id), self.root, prepare)

    def _rebuild(self, generation_id, metadata, destination, prepare=lambda folder: None):
        directory = self.destination / generation_id
        with _restore_staging(destination) as folder:
            modes = authored_modes(metadata, restore_snapshot(directory / "authored", folder))
            with _private_snapshot(directory, metadata["database"]["checksum"]) as snapshot:
                counts = restore_database(snapshot_database(self.database, self.extensions, snapshot), snapshot,
                                          registered_path(folder, self.database_relative), metadata, REHEARSAL_MESSAGE)
            if counts is None:
                raise DomainError("invalid_restore", "Restored operational row counts differ from the saved snapshot")
            if metadata["schema_version"] == 3:
                place_parts(directory / installation_parts.FOLDER, self._installation(directory, metadata), metadata, folder, modes)
            # The Context comes last, at its final place. Until then this marker says that the folder is incomplete.
            marker = self.context.mark_incomplete(folder, generation_id)
            original = self.context.marker_identity(marker)
            prepare(folder)
        context = self.context.restore(directory / CAPTURE_DIRECTORY, metadata["context"], destination,
                                       marker=destination / marker.relative_to(folder), original=original)
        return {"generation_id": generation_id, "destination": str(destination),
                "database": str(destination / self.database_relative), "state": "closed", "record_counts": counts,
                "authored_files": metadata["authored"]["files"], "context": context, "activation_root": str(self.root),
                **block(metadata)}, modes

    def prune(self, *, daily=7, weekly=4):
        if not keeps_some(daily, weekly):
            raise ValueError("Retention must preserve daily and weekly generations")
        found = []
        for path in list(self.destination.iterdir()) if self.destination.exists() else ():
            try:
                _identity(path.name)
            except DomainError:
                continue
            try:
                metadata, created = self._verify_directory(path, path.name)
            except Exception as error:  # what is not verified now is kept, and takes no other's place
                reason = getattr(error, "code", None)
                if isinstance(error, DomainError) and (error.details or {}).get("reason") == "invalid_created_at":
                    reason = "invalid_created_at"
                LOGGER.warning("backup_prune_excluded generation=%s reason=%s", path.name,
                               reason if isinstance(reason, str) else type(error).__name__)
                continue
            found.append((created, path.name, metadata["schema_version"]))
        # Each format is kept on its own, so that an incomplete backup of an earlier one never pushes out a complete one.
        kept, seen = set(), defaultdict(set)
        for created, identity, version in sorted(found, reverse=True):
            for kind, period, limit in (("day", created.date(), daily), ("week", created.isocalendar()[:2], weekly)):
                periods = seen[version, kind]
                if period not in periods and len(periods) < limit:
                    periods.add(period)
                    kept.add(identity)
        removed = [identity for _, identity, _ in found if identity not in kept]
        for identity in removed:
            shutil.rmtree(self.destination / identity)
            self._remember(identity, "expired")
        if removed:
            _fsync_directory(self.destination)
        return sorted(removed)
