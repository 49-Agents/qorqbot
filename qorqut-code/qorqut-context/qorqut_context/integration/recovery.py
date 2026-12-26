from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import stat

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.quiescence import RecoveryBarrierProof
from qorqut_operations.storage.safe_io import atomic_write, parent
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from .. import recovery as component
from ..schema import pick
from .driver import LOCK_NAME
from .queue.queue import require

CAPTURE_DIRECTORY = "context"
INCOMPLETE_MARKER = ".runtime/restore-incomplete.json"
_SUMMARY = {"component", "format", "format_version", "manifest_sha256", "captured_at", "source_repository", "source_runtime",
            "published_commit", "events", "pending_event", "closure_sha256", "closure_objects", "runtime_files", "complete"}
_REFUSALS = {"capture": "backup_incomplete", "verify": "invalid_backup", "restore": "invalid_restore"}


class ProofBarrier:
    """The writer barrier of the Context library, over the host's proof that this very database is quiescent."""

    def __init__(self, proof, database):
        # Not isinstance: a substitute or a subclass could claim a quiescence that nothing checked.
        require(type(proof) is RecoveryBarrierProof, "Recovery capture requires the active recovery barrier proof of its "
                "quiescence", "invalid_configuration")
        self.proof, self.database = proof, database

    def verify_active(self):
        self.proof.verify_active()
        self.proof.require_database(self.database)
        return {"kind": "operations-recovery-barrier", "database": str(self.database.path)}


def _refused(phase, error):
    """The host's error for the library's; what the barrier's proof itself refused stays as it is."""
    if isinstance(error.__cause__, DomainError):
        return error.__cause__
    code = _REFUSALS[phase]
    if error.code == "invalid_capture":
        code = "invalid_backup"
    elif (phase, error.code) == ("restore", "restore_incomplete"):
        code = error.code
    return DomainError(code, f"Context recovery {phase} refused: {error}", retryable=bool(error.retryable),
                       details={"context_code": error.code, **error.details})


@dataclass(frozen=True)
class MarkerIdentity:
    """One exact marker file. A rename of the folder above it changes none of this."""
    entry: tuple
    changed: int
    content: bytes


class _MarkerChanged(Exception):
    pass


_MARKER_ERRORS = (_MarkerChanged, DomainError, LayerError, OSError)


def _identify(folder, name):
    descriptor = private_files.open_read(folder, name, nonblock=True)
    try:
        if not stat.S_ISREG(private_files.stat_folder(descriptor).st_mode):
            raise _MarkerChanged("The restore marker is not a regular file")
        content, info = os.read(descriptor, 65536), private_files.stat_folder(descriptor)
        entry = tuple(getattr(info, f"st_{field}") for field in ("dev", "ino", "mode", "nlink", "size", "mtime_ns"))
        return MarkerIdentity(entry, private_files.changed_at(descriptor), content)
    finally:
        with suppress(OSError):
            os.close(descriptor)


def _not_cleared(reason, **details):
    return DomainError("restore_incomplete", "The Context pair was restored, but its incomplete marker could not be cleared "
                       f"as the one this restore wrote; {reason}", details=details or None)


def _put_back(folder, held, name, error):
    try:
        private_files.rename_entry_exclusive(folder, held, name)
    except FileNotFoundError:
        pass
    except (LayerError, OSError):
        kept = f"the entry that had its name was kept beside it as {held}"
        if isinstance(error, Exception):
            raise _not_cleared(kept, held=held) from error
        error.add_note(f"The restore marker could not be moved back; {kept}")


def _clear(marker, original):
    """Remove the marker only if it is still ``original``.

    Nothing removes a name only while it holds a given file, so the entry is first moved to a name of its own and
    identified again there. Whatever else took the marker's name is put back, never removed."""
    with parent(marker) as (folder, name):
        if original is None or _identify(folder, name) != original:
            raise _MarkerChanged("The restore marker is not the one this restore wrote")
        held = f"{name}.held-{secrets.token_hex(16)}"
        private_files.rename_entry_exclusive(folder, name, held)
        try:
            found = _identify(folder, held)
            if (found.entry, found.content) != (original.entry, original.content):  # The move may set ``changed``.
                raise _MarkerChanged("The restore marker was replaced while it was being cleared")
            with suppress(FileNotFoundError):
                private_files.stat_entry(folder, name)
                raise _MarkerChanged("Another entry took the restore marker's name while it was being cleared")
            private_files.remove_entry(folder, held)
        except BaseException as error:
            _put_back(folder, held, name, error)
            raise
        private_files.sync_folder(folder)


class ContextRecovery:
    """The Context part of an instance's backup. Both locations lie beneath ``operations_root``, also when restored."""

    def __init__(self, repository, runtime, operations_root):
        self.repository, self.runtime, self.operations_root = map(Path, (repository, runtime, operations_root))

    def barrier(self, proof, database):
        return ProofBarrier(proof, database)

    def capture(self, destination, barrier) -> dict:
        """Capture into the new directory ``destination`` and return the summary that ``verify`` takes as ``recorded``."""
        try:
            # Holding the driver's lock refuses the capture while a driver still works.
            return component.capture(self.repository, self.runtime, destination, barrier=barrier, runtime_locks=(LOCK_NAME,))
        except component.RecoveryError as error:
            raise _refused("capture", error) from error

    def verify(self, directory, recorded) -> dict:
        directory = Path(directory)
        try:
            if directory.is_symlink() or not isinstance(recorded, dict) or set(recorded) != _SUMMARY:
                raise component.RecoveryError("invalid_capture", "The recorded Context component is not a current summary")
            verified = component.verify(directory, expected_manifest_sha256=recorded["manifest_sha256"])
        except component.RecoveryError as error:
            raise _refused("verify", error) from error
        require(verified == recorded and (recorded["source_repository"], recorded["source_runtime"])
                == (str(self.repository), str(self.runtime)),
                "The captured Context does not match the generation's recorded Context", "invalid_backup")
        return verified

    def locations(self, root) -> tuple[Path, Path]:
        """The Context repository and runtime of an instance restored at ``root``."""
        repository, runtime = (Path(root) / path.relative_to(self.operations_root) for path in (self.repository, self.runtime))
        return repository, runtime

    def mark_incomplete(self, root, generation_id) -> Path:
        """Record in a staged root that its Context is still to be restored."""
        marker = Path(root) / INCOMPLETE_MARKER
        atomic_write(marker, canonical_bytes({"schema_version": 1, "generation_id": generation_id, "pending": "context"})
                     + b"\n")
        return marker

    def marker_identity(self, marker) -> MarkerIdentity:
        """To be taken while the staged root is still private; ``restore`` clears only this very marker."""
        try:
            with parent(marker) as (folder, name):
                return _identify(folder, name)
        except _MARKER_ERRORS as error:
            raise DomainError("invalid_restore", "The staged restore marker could not be identified") from error

    def restore(self, directory, recorded, root, marker=None, original=None) -> dict:
        """Restore to the locations beneath ``root``, which is the final root: ownership markers hold absolute paths.
        ``marker`` is cleared if its identity is ``original``, and stays after any failure."""
        self.verify(directory, recorded)
        repository, runtime = self.locations(root)
        try:
            report = component.restore(Path(directory), target_repository=repository, target_runtime=runtime,
                                       expected_manifest_sha256=recorded["manifest_sha256"])
        except component.RecoveryError as error:
            raise _refused("restore", error) from error
        if marker is not None:
            try:
                _clear(marker, original)
            except _MARKER_ERRORS as error:
                if isinstance(error, DomainError) and error.code == "restore_incomplete":
                    raise
                raise _not_cleared("the restored files were left in place") from error
        return {**pick(report, "status", "published_commit", "manifest_sha256", "pending_event"),
                "repository": str(repository), "runtime": str(runtime)}
