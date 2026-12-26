from contextlib import AbstractContextManager as TrustedQuiescence, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_context.integration.recovery import CAPTURE_DIRECTORY, ContextRecovery
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import platform, private_files, programs

from qorqut.migration.snapshots import _digest, _fsync_directory, restore_snapshot, verify_snapshot

from qorqut.storage import installation_parts
from qorqut.storage.maintenance_gate import FULL_RESTORE_MESSAGE
from qorqut.storage.recovery import (BackupStore, _restore_publication, _verification_copy, as_failure, authored_modes, block,
                                     finish_rehearsal, keeps_some, place_parts, require_target_projects, require_uuid,
                                     restore_database, snapshot_database)

RESTIC_VERSION = "0.19.1"
_FULL_TAG, GENERATION_TAG = "qorqut-full-recovery", "qorqut-generation:"
_canonical = partial(require_uuid, what="Recovery generation")


def _misconfigured(message):
    return DomainError("invalid_configuration", message)


def _incomplete(message):
    return DomainError("backup_incomplete", message)


def absolute(value):
    return Path(os.path.abspath(value))


def overlap(path, other):
    return path.is_relative_to(other) or other.is_relative_to(path)


def require_context(value, message):
    if not hasattr(value, "__enter__") or not hasattr(value, "__exit__"):
        raise _misconfigured(message)


def _no_symlink_ancestors(path):
    try:
        linked = any(current.is_symlink() for current in (path, *path.parents))
    except OSError as error:
        raise _misconfigured("Recovery path cannot be inspected") from error
    if linked:
        raise _misconfigured("Recovery paths cannot cross symbolic links")


def _git_line(path, what):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        with os.fdopen(private_files.open_read(path.parent, path.name), "rb") as stream:
            regular, data = stat.S_ISREG(os.fstat(stream.fileno()).st_mode), stream.read(4097)
    except (OSError, ValueError) as error:
        raise _incomplete(f"{what} cannot be read") from error
    try:
        line, end, rest = data.decode().partition("\n")
    except UnicodeDecodeError as error:
        raise _incomplete(f"{what} is invalid") from error
    if not regular or len(data) > 4096 or not line or not end or rest:
        raise _incomplete(f"{what} is invalid")
    return line


def _contained_git_path(value, base, root_git, what):
    path = absolute(base / value)
    if not path.is_relative_to(root_git):
        raise _incomplete(f"{what} points outside the installation")
    for current in (*reversed(path.parents), path):
        if current.is_relative_to(root_git):
            try:
                mode = current.lstat().st_mode
            except OSError as error:
                raise _incomplete(f"{what} is missing") from error
            if stat.S_ISLNK(mode):
                raise _incomplete(f"{what} crosses a symbolic link")
    if not stat.S_ISDIR(mode):
        raise _incomplete(f"{what} is not a contained directory")
    return path


def _validate_linked_gitdir(git_file, root_git):
    metadata, directory, shared = (instruction_text("full-recovery-registered-project-git-" + name)
                                   for name in ("metadata", "directory", "common-directory"))
    line = _git_line(git_file, metadata)
    if not line.startswith("gitdir: "):
        raise _incomplete("Registered project Git metadata is invalid")
    gitdir = _contained_git_path(line.removeprefix("gitdir: "), git_file.parent, root_git, directory)
    common = gitdir / "commondir"
    if os.path.lexists(common) and _contained_git_path(_git_line(common, shared), gitdir, root_git, shared) != root_git:
        raise _incomplete("Registered project Git common directory is not the installation Git directory")


def _project_folders(authority, unreadable, invalid):
    """Relative to the operations root. ``unreadable`` and ``invalid`` are the errors to raise."""
    try:
        projects = json.loads((authority / "authored/manifest.json").read_text(encoding="utf-8"))["projects"]
    except (OSError, TypeError, ValueError, KeyError) as error:
        raise unreadable from error
    for project in projects:
        try:
            folder = Path(project["root"])
        except (TypeError, KeyError) as error:
            raise invalid from error
        if folder.is_absolute() or ".." in folder.parts or not folder.parts:
            raise invalid
        yield folder


def _mode(path, problem):
    """0 when nothing is there."""
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0
    except OSError as error:
        raise _incomplete(problem) from error


def _require_single(snapshots):
    if len(snapshots) != 1:
        raise DomainError("invalid_backup", "Recovery generation must resolve to exactly one encrypted snapshot")


def _require_password_file(path):
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise _misconfigured("Restic password file is unavailable") from error
    if not stat.S_ISREG(mode):
        raise _misconfigured("Restic password file must be an ordinary file")
    if mode & 0o077:
        raise _misconfigured("Restic password file must not be group or world readable")


def _restic_time(value):
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            raise ValueError
    except (AttributeError, TypeError, ValueError) as error:
        raise _misconfigured("Recovery clock must return an ISO-8601 timestamp with a timezone") from error
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class ResticBinary:
    executable: Path | str
    sha256: str

    def __post_init__(self):
        if not re.fullmatch("[0-9a-f]{64}", self.sha256):
            raise _misconfigured("Restic binary checksum must be a SHA-256 digest")
        object.__setattr__(self, "executable", absolute(self.executable))
        self.verify()

    def verify(self):
        """Called before each launch: an earlier look proves nothing."""
        _no_symlink_ancestors(self.executable)
        try:
            mode = self.executable.lstat().st_mode
        except OSError as error:
            raise _misconfigured("Pinned restic executable is unavailable") from error
        if not stat.S_ISREG(mode) or not mode & stat.S_IXUSR:
            raise _misconfigured("Pinned restic executable must be an executable regular file")
        if _digest(self.executable) != self.sha256:
            raise _misconfigured("Pinned restic executable checksum does not match")


class _Restic:
    def __init__(self, binary, repository, password_file, *, timeout_seconds, installation_tag, earlier_tag):
        self.binary, self.repository, self.password_file, self.timeout = binary, repository, password_file, timeout_seconds
        # New snapshots carry the first tag. Those of an earlier version under the second are read and pruned on their own.
        self.tags = [installation_tag, earlier_tag]
        self._version_checked = False

    def _launch(self, arguments, environment=None, **options):
        return subprocess.run([str(self.binary.executable), *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", check=False,
                              env={"PATH": programs.system_path(), **(environment or {})}, timeout=self.timeout, **options)

    def _check_version(self):
        self.binary.verify()
        try:
            done = self._launch(["version"])
        except subprocess.TimeoutExpired as error:
            raise _misconfigured("Pinned restic version check timed out") from error
        except OSError as error:
            raise _misconfigured("Pinned restic command could not run") from error
        if done.returncode or not done.stdout.startswith("restic " + RESTIC_VERSION + " "):
            raise _misconfigured("Pinned restic version does not match the recovery contract")
        self._version_checked = True

    def _run(self, arguments, *, json_output=False):
        self.binary.verify()
        _no_symlink_ancestors(self.password_file)
        _require_password_file(self.password_file)
        if not self._version_checked:
            self._check_version()
        # The child creates only private files; Windows has no umask.
        private = {} if platform.family() == "windows" else {"umask": 0o077}
        cache = private_files.make_temporary_folder(prefix=".restic-cache-")
        try:
            # restic reads ``--time`` in the zone of its process, and ``_restic_time`` writes UTC.
            done = self._launch(["--repo", str(self.repository), "--password-file", str(self.password_file),
                                 *(["--json"] if json_output else []), *arguments],
                                {"RESTIC_CACHE_DIR": str(cache), "TZ": "UTC"}, **private)
        except (subprocess.TimeoutExpired, OSError) as error:
            late = isinstance(error, subprocess.TimeoutExpired)
            raise DomainError(
                "backup_incomplete", "Encrypted recovery repository command timed out" if late else
                "Pinned restic command could not run", retryable=True,
                details={"owner_message": installation_parts.RESTIC_DID_NOT_FINISH}) from (None if late else error)
        finally:
            shutil.rmtree(cache, ignore_errors=True)
        if done.returncode:
            raise DomainError("invalid_backup", "Encrypted recovery repository command failed")
        return done.stdout

    def initialized(self):
        return (self.repository / "config").is_file()

    def init(self):
        self._run(["init"])

    def snapshots(self, generation=None):
        wanted = [",".join([_FULL_TAG, tag, *([GENERATION_TAG + generation] if generation else [])]) for tag in self.tags]
        output = self._run(["snapshots", "--tag", wanted[0], "--tag", wanted[1]], json_output=True)
        try:
            found = json.loads(output)
        except (TypeError, ValueError):
            found = None
        if not isinstance(found, list):
            raise DomainError("invalid_backup", "Encrypted recovery repository returned an invalid snapshot list")
        return found

    def backup(self, paths, generation, timestamp, *, excludes=()):
        try:
            self._run(["backup", "--host", "qorqut-full-installation", "--tag", _FULL_TAG, "--tag", self.tags[0], "--tag",
                       GENERATION_TAG + generation, "--time", timestamp,
                       *(item for pattern in excludes for item in ("--exclude", pattern)), *map(str, paths)])
        except DomainError as error:
            if error.code != "invalid_backup":
                raise
            # restic also stores a snapshot when it could not read some of the files. A retry would take it for a whole one.
            try:
                for snapshot in self.snapshots(generation):
                    self._run(["forget", snapshot["short_id"]])
            except DomainError:
                error.add_note("What restic stored of this generation could not be removed.")
            raise

    def verify(self):
        self._run(["check", "--read-data-subset=100%"])

    def restore(self, snapshot_id, target):
        self._run(["restore", snapshot_id, "--target", str(target), "--overwrite", "never"])

    def dump(self, snapshot_id, path):
        return self._run(["dump", snapshot_id, str(path)])

    def forget(self, *, daily, weekly):
        for tag in self.tags:
            self._run(["forget", "--tag", f"{_FULL_TAG},{tag}", "--group-by", "host", "--keep-daily", str(daily),
                       "--keep-weekly", str(weekly), "--prune"])


class FullRecoveryStore:
    def __init__(self, database, paths, *, extensions, repository, password_file, authority_staging, restic: ResticBinary,
                 initialize_repository: bool = False, command_timeout_seconds: int = 1800, clock=utc_now):
        self.database, self.paths, self.extensions, self.clock = database, paths, extensions, clock
        self.root, self.repository, self.password_file, self.authority_staging = guarded = tuple(
            map(absolute, (paths.operations, repository, password_file, authority_staging)))
        self.initialize_repository, self.command_timeout_seconds = initialize_repository, command_timeout_seconds
        if self.root.is_symlink() or self.root.exists() and not self.root.is_dir():
            raise _misconfigured("Operations root must be an ordinary directory")
        if type(command_timeout_seconds) is not int or not 1 <= command_timeout_seconds <= 3600:
            raise _misconfigured("Restic command timeout must be between 1 and 3600 seconds")
        self._repository_preexisted = self.repository.exists()
        for path in guarded:
            _no_symlink_ancestors(path)
        if any(overlap(path, self.root) for path in guarded[1:]):
            raise _misconfigured("Recovery repository, password file, and staging must be outside project mounts")
        for path, other, message in (
                (self.authority_staging, self.repository, "Authority staging must not overlap the encrypted repository"),
                (self.password_file, self.repository, "Restic password file must not overlap the encrypted repository"),
                (self.password_file, self.authority_staging, "Restic password file must not overlap authority staging")):
            if overlap(path, other):
                raise _misconfigured(message)
        for path, message in ((self.repository, "Encrypted recovery repository must be a directory"),
                              (self.authority_staging, "Authority staging must be a directory")):
            if path.exists() and not path.is_dir():
                raise _misconfigured(message)
        _require_password_file(self.password_file)
        try:
            self.database_relative = absolute(database.path).relative_to(self.root)
        except (AttributeError, ValueError) as error:
            raise _misconfigured("Database must be located under the operations root") from error
        installation = sha256(str(self.root).encode()).hexdigest()
        self.restic = _Restic(restic, self.repository, self.password_file, timeout_seconds=command_timeout_seconds,
                              installation_tag="qorqut-installation-v3:" + installation,
                              earlier_tag="qorqut-installation:" + installation)
        self.context = ContextRecovery(paths.context, paths.context_runtime, paths.operations)

    def _authority_source(self, generation):
        return self.authority_staging / generation

    def _raw_path(self, raw, original):
        """Where restic puts ``original`` below the folder it restores into."""
        if not Path(original).is_absolute():
            raise DomainError("invalid_backup", "Recovery source path is not absolute")
        return raw / Path(original).relative_to("/")

    def _runtime_sources(self, authority):
        # Linked worktrees of the projects keep their Git data here. A file or link instead could lead to any repository.
        root_git = self.root / ".git"
        installation_mode = _mode(root_git, "Installation Git metadata cannot be inspected")
        if installation_mode and not stat.S_ISDIR(installation_mode):
            raise _incomplete("Installation Git metadata is not a contained directory")
        sources = [authority]
        for folder in _project_folders(
                authority, DomainError("invalid_backup", "Authority snapshot has no valid registered-project manifest"),
                DomainError("invalid_backup", "Authority snapshot has an invalid registered project path")):
            code, git = self.root / folder / "code", self.root / folder / ".git"
            if mode := _mode(code, "Registered project code root cannot be inspected"):
                if not stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):  # restic saves a link as the link itself
                    raise _incomplete("Registered project code root is not a directory or link")
                sources.append(code)
            mode = _mode(git, "Registered project Git metadata cannot be inspected")
            if stat.S_ISDIR(mode):
                sources.append(git)
            elif stat.S_ISREG(mode):  # a linked worktree's file, which is saved with the authored files
                if not installation_mode:
                    raise _incomplete("Linked project Git metadata requires an installation Git directory")
                _validate_linked_gitdir(git, root_git)
            elif mode:
                raise _incomplete("Registered project Git metadata is not a regular file or directory")
        return sources

    def _snapshot(self, generation):
        snapshots = self.restic.snapshots(generation)
        _require_single(snapshots)
        if not isinstance(snapshots[0].get("short_id"), str) or GENERATION_TAG + generation not in snapshots[0].get("tags", []):
            raise DomainError("invalid_backup", "Encrypted snapshot does not bind its recovery generation")
        return snapshots[0]

    def _authority_store(self):
        return BackupStore(self.database, self.paths, destination=self.authority_staging, extensions=self.extensions,
                           clock=self.clock, full=True)

    def _result(self, generation_id, snapshot, created_at, sources, saved):
        return {"generation_id": generation_id, "snapshot_id": snapshot["short_id"],
                "created_at": snapshot.get("time", created_at), "source_root": str(self.root),
                "sources": [str(path) for path in sources], "state": "complete", **block(saved)}

    def _verified(self, generation_id, snapshot):
        self.restic.verify()
        output = self.restic.dump(snapshot["short_id"], self.authority_staging / generation_id / "generation.json")
        try:
            saved = installation_parts.described(json.loads(output))
        except (ValueError, KeyError, TypeError) as error:
            raise DomainError("invalid_backup", "Authority snapshot has no valid generation record") from error
        return self._result(generation_id, snapshot, "", snapshot.get("paths", ()), saved), saved

    def create(self, generation_id: str, *, quiescence: TrustedQuiescence, daily: int = 7, weekly: int = 4):
        _canonical(generation_id)
        if not self.root.is_dir():
            raise _misconfigured("Full recovery capture requires the operations root to exist")
        if not keeps_some(daily, weekly):
            raise DomainError("validation_error", "Retention must preserve positive daily and weekly generations")
        require_context(quiescence, "Full recovery requires a trusted quiescence context manager")
        if self.restic.initialized() and (stored := self.restic.snapshots(generation_id)):
            _require_single(stored)
            # An earlier try stored it and ended, or failed its check, before the row could say so.
            result, saved = self._verified(generation_id, self._snapshot(generation_id))
            self._authority_store()._remember(generation_id, "complete", metadata=saved, path=self.repository)
            return result
        for folder in (self.repository, self.authority_staging):
            private_files.make_private_folders(folder)
            private_files.set_private(folder, mode=0o700)
        authority = self.authority_staging / generation_id
        if authority.exists():
            raise DomainError("invalid_backup", "Unverified authority staging already exists for this generation")
        try:
            with quiescence as barrier:
                store = self._authority_store()
                saved = store.create(generation_id, barrier=barrier)
                try:
                    sources = self._runtime_sources(authority)
                    if not self.restic.initialized():
                        if not self.initialize_repository or self._repository_preexisted and any(self.repository.iterdir()):
                            raise _misconfigured("Recovery repository must be explicitly initialized before capture")
                        self.restic.init()
                    timestamp = self.clock()
                    self.restic.backup(sources, generation_id, _restic_time(timestamp), excludes=())
                    snapshot = self._snapshot(generation_id)
                    self.restic.verify()
                except Exception as error:
                    failure = as_failure(error)
                    store._record_failure(generation_id, failure, authority, path=self.repository)
                    if isinstance(error, OSError):
                        raise failure  # it says why, also for lack of space
                    raise
                store._remember(generation_id, "complete", metadata=saved, path=self.repository)
            self.restic.forget(daily=daily, weekly=weekly)
            return self._result(generation_id, snapshot, timestamp, sources, saved)
        finally:
            shutil.rmtree(authority, ignore_errors=True)  # not encrypted, so it stays only while restic reads it

    def verify(self, generation_id: str):
        return self._verified(generation_id, self._snapshot(_canonical(generation_id)))[0]

    def _restore_authority(self, authority: Path, generation_id: str, target: Path):
        """Returns ``(Context metadata, marker of the unfinished restore, block, folder modes)``; the Context is only verified."""
        def unverified(error):
            failure = DomainError("invalid_restore", "Restored authority bytes do not pass generation verification")
            failure.__cause__ = error
            return failure

        try:
            metadata = json.loads((authority / "generation.json").read_text(encoding="utf-8"))
            if (metadata["schema_version"] not in (2, 3) or metadata["generation_id"] != generation_id
                    or metadata["database_relative_path"] != self.database_relative.as_posix() or metadata["state"] != "complete"):
                raise ValueError
            context = metadata["context"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise unverified(error)
        self.context.verify(authority / CAPTURE_DIRECTORY, context)
        try:
            snapshot, manifest = authority / "state.sqlite3", verify_snapshot(authority / "authored")
            if manifest.root != self.root:
                raise ValueError
            require_target_projects(manifest, snapshot, self.paths)
            modes = authored_modes(metadata, manifest)
            restore_snapshot(authority / "authored", target)
            if restore_database(snapshot_database(self.database, self.extensions, snapshot), snapshot,
                                target / self.database_relative, metadata, FULL_RESTORE_MESSAGE) is None:
                raise ValueError
            if metadata["schema_version"] == 3:
                component = authority / installation_parts.FOLDER
                place_parts(component, installation_parts.verify(component, metadata["installation"], _verification_copy),
                            metadata, target, modes)
            _fsync_directory(target)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError) as error:
            raise unverified(error)
        return context, self.context.mark_incomplete(target, generation_id), block(installation_parts.described(metadata)), modes

    def _merge_runtime(self, raw_root, target, authority):
        def move(relative, conflict, unsafe):
            source, destination = raw_root / relative, target / relative
            if os.path.lexists(source):
                if os.path.lexists(destination):
                    raise DomainError("invalid_restore", conflict)
                private_files.make_private_folders(destination.parent)
                if destination.parent.is_symlink():
                    raise DomainError("invalid_restore", unsafe)
                os.rename(source, destination)

        for folder in _project_folders(
                authority, DomainError("invalid_backup", "Restored authority manifest is invalid"),
                DomainError("invalid_restore", "Restored authority manifest has an invalid project path")):
            move(folder / "code", "Restored project code tree conflicts", "Restored project code parent is not safe")
            move(folder / ".git", "Restored project Git metadata conflicts with authority data",
                 "Restored project Git parent is not safe")
        move(".git", "Restored runtime tree conflicts with authority data", "Restored runtime parent is not safe")

    def restore_in_place(self, generation_id: str, select, prepare):
        """``select(authority)`` gives the extension selection, because the installation's own list is lost too."""
        return self._rebuild(_canonical(generation_id), self.root, select, prepare)

    def _rebuild(self, generation_id, destination, select=None, prepare=lambda folder: None):
        snapshot = self._snapshot(generation_id)
        self.restic.verify()
        private_files.make_private_folders(destination.parent)
        with _restore_publication(destination, ".full-recovery-") as (raw, publish):
            restored = partial(self._raw_path, raw)

            try:
                self.restic.restore(snapshot["short_id"], raw)
                authority, staging = restored(self._authority_source(generation_id)), raw / "rehearsal-root"
                if not authority.is_dir():
                    raise DomainError("invalid_restore", "Encrypted snapshot omitted the authority generation")
                for path in snapshot.get("paths", ()):
                    if not os.path.lexists(restored(path)):
                        raise DomainError("invalid_restore", f"The restored backup lacks {path}", details={"path": path})
                if select is not None:
                    self.extensions = select(authority)
                context, marker, held, modes = self._restore_authority(authority, generation_id, staging)
                original = self.context.marker_identity(marker)
                self._merge_runtime(restored(self.root), staging, authority)
                prepare(staging)
                publish(staging.name)
                # The Context comes last, at its final place; until then the marker stays.
                context = self.context.restore(authority / CAPTURE_DIRECTORY, context, destination,
                                               marker=destination / marker.relative_to(staging), original=original)
            finally:
                # ``rmtree`` fails on a very deep tree, and its failure would hide the real one.
                with suppress(OSError):
                    installation_parts.empty_tree(raw)
                shutil.rmtree(raw, ignore_errors=True)
        return {"generation_id": generation_id, "snapshot_id": snapshot["short_id"], "destination": str(destination),
                "activation_root": str(self.root), "state": "closed", "scope": "installation_without_secrets",
                "context": context, **held}, modes

    def restore(self, generation_id: str, destination: Path | str):
        _canonical(generation_id)
        destination = absolute(destination)
        _no_symlink_ancestors(destination)
        if (overlap(destination, self.root)
                or destination.exists() and (not destination.is_dir() or any(destination.iterdir()))):
            raise DomainError("invalid_restore", "Full recovery restore requires an empty, separate directory")
        return finish_rehearsal(destination, *self._rebuild(generation_id, destination))

    def restore_original_root(self, generation_id: str, *, quiescence: TrustedQuiescence):
        _canonical(generation_id)
        require_context(quiescence, "Original-path recovery requires a trusted quiescence context manager")
        _no_symlink_ancestors(self.root)
        if self.root.exists() and (not self.root.is_dir() or any(self.root.iterdir())):
            raise DomainError("invalid_restore", "Original-path recovery refuses a live or nonempty operations root")
        with quiescence:
            return finish_rehearsal(self.root, *self._rebuild(generation_id, self.root))
