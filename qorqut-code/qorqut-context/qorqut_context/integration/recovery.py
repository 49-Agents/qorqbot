"""The required Context recovery component: the shared Context repository and runtime as one capture.

``qorqut_context.recovery`` owns capture, verification and relocated restore of the Context pair. This module
binds it to an instance: the repository, runtime and operations root are explicit values the host supplies (from its
``InstancePaths`` through ``ContextLocations``), the writer barrier is the actual
Operations ``RecoveryBarrierProof`` (never inferred from a gate, claim or lock observation, and never a
method-shaped substitute; the library itself stays structural), library failures become the
host's stable ``DomainError`` codes, and a rehearsal restore records an explicit incomplete marker until the
restored pair has passed the library's final ownership and event-integrity checks.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import stat

from qorqut_context import recovery as component
from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.quiescence import RecoveryBarrierProof
from qorqut_operations.storage.safe_io import atomic_write, parent
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from qorqut_context.integration.driver import LOCK_NAME as QUEUE_DRIVER_LOCK

CAPTURE_DIRECTORY = "context"
# The host's own advisory lock files directly in the Context runtime: the queue driver's. Each is empty and is held
# by the capture while it exists, so a driver that is still processing a queue item refuses the capture.
RUNTIME_LOCKS = (QUEUE_DRIVER_LOCK,)
INCOMPLETE_MARKER = ".runtime/restore-incomplete.json"
SUMMARY_KEYS = ("component", "format", "format_version", "manifest_sha256", "captured_at", "source_repository",
                "source_runtime", "published_commit", "events", "pending_event", "closure_sha256", "closure_objects",
                "runtime_files", "complete")


class ProofBarrier:
    """The library's structural ``WriterBarrier`` over the one actual ``RecoveryBarrierProof`` and the operational database.

    Only the exact Operations proof type, yielded by a ``RecoveryQuiescer`` window, is accepted: a method-shaped
    substitute, a subclass or anything else is refused at construction. Every check asks the proof itself whether
    its window is still the active one in this thread and that it froze this very database; an ended or foreign
    proof raises its own ``recovery_not_quiescent``, with no fallback inference.
    """

    def __init__(self, proof, database):
        if type(proof) is not RecoveryBarrierProof:
            raise DomainError("invalid_configuration",
                              "Recovery capture requires the active recovery barrier proof of its quiescence")
        self.proof, self.database = proof, database

    def verify_active(self):
        self.proof.verify_active()
        self.proof.require_database(self.database)
        return {"kind": "operations-recovery-barrier", "database": str(self.database.path)}


def _translate(error, phase):
    """A stable host error for a library refusal; a refusal by the proof itself is passed through unchanged."""
    cause = error.__cause__
    if isinstance(cause, DomainError):
        return cause
    code = {"capture": "backup_incomplete", "verify": "invalid_backup", "restore": "invalid_restore"}[phase]
    if error.code == "invalid_capture":
        code = "invalid_backup"
    elif phase == "restore" and error.code == "restore_incomplete":
        code = "restore_incomplete"
    return DomainError(code, f"Context recovery {phase} refused: {error}", retryable=bool(error.retryable),
                       details={"context_code": error.code, **error.details})


@dataclass(frozen=True)
class MarkerIdentity:
    """One exact marker file: the file itself, when its metadata last changed, and its bytes.

    Publication renames the folder above the marker, which moves none of these. The access time is left out because
    reading moves it.
    """

    entry: tuple
    changed: int
    content: bytes


class _MarkerChanged(Exception):
    """The entry at the marker's name is not provably the marker this restore wrote."""


_MARKER_ERRORS = (_MarkerChanged, DomainError, LayerError, OSError)


def _marker_identity(folder, name):
    """The marker as its own open file answers for it, never through a link and never waiting for a pipe's writer."""
    descriptor = private_files.open_read(folder, name, nonblock=True)
    try:
        if not stat.S_ISREG(private_files.stat_folder(descriptor).st_mode):
            raise _MarkerChanged("The restore marker is not a regular file")
        content = os.read(descriptor, 65536)
        info = private_files.stat_folder(descriptor)
        return MarkerIdentity((info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns),
                              private_files.changed_at(descriptor), content)
    finally:
        with suppress(OSError):  # It was only read; the first failure is the one to report.
            os.close(descriptor)


def _marker_incomplete(reason, **details):
    return DomainError("restore_incomplete", "The Context pair was restored, but its incomplete marker could not be cleared "
                       f"as the one this restore wrote; {reason}", details=details or None)


def _remove_marker(folder, name, original):
    """Remove the marker that was just identified, without ever removing an entry that took its name since.

    No system call removes a name only while it holds one given file. The entry is first moved to a held name beside it
    and identified again there, so what arrived after the first check is moved back, never removed. Neither move
    replaces an entry. This is not atomic: the marker's name is empty for a moment, where a stopped process leaves the
    held file, and a change to the held file between its check and its removal is not seen.
    """
    held = f"{name}.held-{secrets.token_hex(16)}"
    private_files.rename_entry_exclusive(folder, name, held)
    try:
        found = _marker_identity(folder, held)
        if (found.entry, found.content) != (original.entry, original.content):  # The move itself may set the change time.
            raise _MarkerChanged("The restore marker was replaced while it was being cleared")
        with suppress(FileNotFoundError):
            private_files.stat_entry(folder, name)
            raise _MarkerChanged("Another entry took the restore marker's name while it was being cleared")
        private_files.remove_entry(folder, held)
    except BaseException as error:
        try:
            private_files.rename_entry_exclusive(folder, held, name)
        except FileNotFoundError:
            pass  # Nothing is held any more.
        except (LayerError, OSError):
            kept = f"the entry that had its name was kept beside it as {held}"
            if isinstance(error, Exception):
                raise _marker_incomplete(kept, held=held) from error
            error.add_note(f"The restore marker could not be moved back; {kept}")
        raise
    private_files.sync_folder(folder)


def _clear_marker(marker, original):
    """Remove ``marker`` if it is still the unchanged ``original``; refuse any other entry and leave it in place."""
    with parent(marker) as (folder, name):
        if original is None or _marker_identity(folder, name) != original:
            raise _MarkerChanged("The restore marker is not the one this restore wrote")
        _remove_marker(folder, name, original)


class ContextRecovery:
    """Capture, verify and restore the instance's Context pair at the repository and runtime the host names, both beneath
    ``operations_root`` (restored pairs keep their position relative to it)."""

    def __init__(self, repository, runtime, operations_root):
        self.repository, self.runtime, self.operations_root = Path(repository), Path(runtime), Path(operations_root)

    def barrier(self, proof, database):
        return ProofBarrier(proof, database)

    def capture(self, destination, barrier) -> dict:
        """Capture into the new ``destination`` under a ``ProofBarrier``; returns the recorded summary."""
        try:
            return component.capture(self.repository, self.runtime, destination, barrier=barrier,
                                     runtime_locks=RUNTIME_LOCKS)
        except component.RecoveryError as error:
            raise _translate(error, "capture") from error

    def verify(self, directory, recorded) -> dict:
        """Verify ``directory`` against the recorded summary and this instance's Context identity."""
        directory = Path(directory)
        try:
            if directory.is_symlink() or not isinstance(recorded, dict) or set(recorded) != set(SUMMARY_KEYS):
                raise component.RecoveryError("invalid_capture", "The recorded Context component is not a current summary")
            verified = component.verify(directory, expected_manifest_sha256=recorded["manifest_sha256"])
        except component.RecoveryError as error:
            raise _translate(error, "verify") from error
        if (verified != recorded or recorded["source_repository"] != str(self.repository)
                or recorded["source_runtime"] != str(self.runtime)):
            raise DomainError("invalid_backup", "The captured Context does not match the generation's recorded Context")
        return verified

    def locations(self, root) -> tuple[Path, Path]:
        """The Context repository and runtime of a restored instance rooted at ``root``."""
        root = Path(root)
        return (root / self.repository.relative_to(self.operations_root),
                root / self.runtime.relative_to(self.operations_root))

    def mark_incomplete(self, root, generation_id) -> Path:
        """Record, in a staged restore root, that its Context has not yet been restored and verified."""
        marker = Path(root) / INCOMPLETE_MARKER
        atomic_write(marker, canonical_bytes({"schema_version": 1, "generation_id": generation_id,
                                              "pending": "context"}) + b"\n")
        return marker

    def marker_identity(self, marker) -> MarkerIdentity:
        """The marker just written in the private staging root, taken before publication exposes it to other writers."""
        try:
            with parent(marker) as (folder, name):
                return _marker_identity(folder, name)
        except _MARKER_ERRORS as error:
            raise DomainError("invalid_restore", "The staged restore marker could not be identified") from error

    def restore(self, directory, recorded, root, marker=None, original=None) -> dict:
        """Restore the verified capture to the Context locations beneath ``root`` and clear ``marker``.

        ``root`` is the final restored operations root: the library rebinds the two ownership markers to the
        paths it is given, so the pair is restored where it will live, never in a staging directory. Nothing
        is started, repaired or replayed; a failure leaves the marker and the library's phase journal.

        Only the marker whose staged ``marker_identity`` is ``original`` is cleared. A missing, changed, replaced or
        unreadable marker is ``restore_incomplete``, and the entry at its name is kept.
        """
        self.verify(directory, recorded)
        repository, runtime = self.locations(root)
        try:
            report = component.restore(Path(directory), target_repository=repository, target_runtime=runtime,
                                       expected_manifest_sha256=recorded["manifest_sha256"])
        except component.RecoveryError as error:
            raise _translate(error, "restore") from error
        if marker is not None:
            try:
                _clear_marker(marker, original)
            except _MARKER_ERRORS as error:
                if isinstance(error, DomainError) and error.code == "restore_incomplete":
                    raise
                raise _marker_incomplete("the restored files were left in place") from error
        return {key: report[key] for key in ("status", "published_commit", "manifest_sha256", "pending_event")
                if key in report} | {"repository": str(repository), "runtime": str(runtime)}
