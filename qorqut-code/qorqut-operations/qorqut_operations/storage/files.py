from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path

from qorqut_operations.contracts import DomainError, is_canonical_uuid

from . import safe_io
from .directories import DirectoryEffects, PUBLISHED, RegisteredDirectoryTarget, STAGED, UNTOUCHED, observe_directory
from .directory_layout import ACTION as DIRECTORY_ACTION
from .locks import LockPaths, held_lock
from .receipts import ApplyReceipts, stored_plan


@dataclass(frozen=True)
class RegisteredFileTarget:
    root: Path
    relative_path: str

    def resolve(self) -> Path:
        path, root = safe_io.below(self.root, self.relative_path, "file"), Path(self.root).absolute()
        if path == root or not path.resolve().is_relative_to(root):
            raise DomainError("forbidden", "Registered file escaped its namespace")
        return path


def _digest(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def file_values(content: bytes | None, *, before_hash: str | None):
    """No content deletes the file; no ``before_hash`` expects that none exists."""
    return {"content_b64": None if content is None else base64.b64encode(content).decode(),
            "before_hash": before_hash.removeprefix("sha256:") if before_hash else None, "after_hash": _digest(content)}


def file_hash(path: Path):
    return safe_io.file_hash(path)


def _prepared_content(change):
    values = change.values
    if set(values) != {"content_b64", "before_hash", "after_hash"}:
        raise DomainError("invalid_plan", "Prepared file effect has invalid fields")
    encoded = values["content_b64"]
    try:
        content = None if encoded is None else base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise DomainError("invalid_plan", "Prepared file content is invalid") from exc
    if _digest(content) != values["after_hash"] or change.action not in ("write", "delete"):
        raise DomainError("invalid_plan", "Prepared file hash/action is invalid")
    if (change.action == "delete") != (content is None):
        raise DomainError("invalid_plan", "Prepared file action does not match content")
    return content


class FileApplier:
    """``resolve_target(resource)`` returns a registered target. For fault checks, ``after_replace(resource)`` follows each file
    replacement and ``after_phase(resource, phase)`` each step of a directory."""

    def __init__(self, database, resolve_target, *, locks: LockPaths, after_replace=None, after_phase=None):
        if not isinstance(locks, LockPaths):
            raise TypeError("File application needs explicit LockPaths")
        self.database, self.resolve_target, self.locks = database, resolve_target, locks
        self.after_replace, self.after_phase = after_replace, after_phase
        self.directories = DirectoryEffects(database, self._phase)

    def _phase(self, resource, phase):
        if self.after_phase is not None:
            self.after_phase(resource, phase)

    def _directory(self, change):
        target = self.resolve_target(change.resource)
        if not isinstance(target, RegisteredDirectoryTarget):
            raise TypeError("A directory effect needs a registered directory target")
        return target

    def observed_hash(self, change):
        if change.action == DIRECTORY_ACTION:
            return observe_directory(self._directory(change))
        return file_hash(self.resolve_target(change.resource).resolve())

    def effect_state(self, receipt_id, change):
        """``(nothing was applied, exactly the old or the new state exists)``"""
        if change.action == DIRECTORY_ACTION:
            condition = self.directories.condition(receipt_id, change, self._directory(change))
            return condition in (UNTOUCHED, STAGED), condition in (UNTOUCHED, STAGED, PUBLISHED)
        found, before = self.observed_hash(change), change.values["before_hash"]
        return found == before, found in (before, change.values["after_hash"])

    def verify_directory(self, change, progress):
        self.directories.verify(self._directory(change), progress)

    def receipt_lock(self, receipt_id):
        if not is_canonical_uuid(receipt_id):
            raise DomainError("validation_error", "Invalid application receipt ID")
        return held_lock(self.locks.apply / f"{receipt_id}.lock", DomainError(
            "busy", "Application receipt is already executing", retryable=True), timeout=self.database.busy_timeout)

    @contextmanager
    def _receipts(self):
        with self.database.transaction() as uow:
            yield ApplyReceipts(uow)

    def _stored(self, receipt_id):
        with self.database.read() as uow:
            return ApplyReceipts(uow).get(receipt_id)

    def release_unchanged(self, receipt_id, error: DomainError):
        """Fails the change and releases its claims, but only when every file is as it was before."""
        with self.receipt_lock(receipt_id):
            unchanged = {}
            for change in stored_plan(self._stored(receipt_id)).changes:
                if change.kind != "file":
                    continue
                found = None
                if change.action == DIRECTORY_ACTION:
                    self.directories.release(receipt_id, change, self._directory(change))
                elif (found := self.observed_hash(change)) != change.values["before_hash"]:
                    raise DomainError("apply_incomplete", "Application has file effects; claims must remain for recovery")
                unchanged[ApplyReceipts.progress_key(change.resource)] = found
            with self._receipts() as receipts:
                return receipts.release_unapplied(receipt_id, error, verified_before=unchanged)

    def apply(self, receipt_id):
        """The receipt's progress once every file effect is applied; writing the records is left to the caller."""
        with self.receipt_lock(receipt_id):
            with self._receipts() as receipts:
                row = receipts.claim_resources(receipt_id)
            if row["state"] == "applied":
                return row["progress_json"]
            plan = stored_plan(row)
            try:
                for change in plan.changes:
                    if change.kind != "file":
                        continue
                    if change.action == DIRECTORY_ACTION:
                        self.directories.apply(receipt_id, change, self._directory(change))
                    else:
                        self._apply_file(receipt_id, change)
                return self._stored(receipt_id)["progress_json"]
            except (DomainError, OSError) as exc:
                refused = isinstance(exc, DomainError)
                error = exc if refused else DomainError("file_apply_failed", "Managed file application failed")
                with self._receipts() as receipts:
                    receipts.fail(receipt_id, error)
                if refused:
                    raise
                raise error from exc

    def _apply_file(self, receipt_id, change):
        target = self.resolve_target(change.resource)
        if not isinstance(target, RegisteredFileTarget):
            raise TypeError("File resolver must return a registered target")
        path, content = target.resolve(), _prepared_content(change)
        before, after = change.values["before_hash"], change.values["after_hash"]
        found = file_hash(path)
        if found not in (before, after):
            raise DomainError("revision_conflict", "Managed file changed outside the prepared operation")
        if found != after:
            if content is None:
                safe_io.unlink(path, expected_hash=before)
            else:
                safe_io.atomic_write(path, content, expected_hash=before)
            if self.after_replace is not None:
                self.after_replace(change.resource)
        if file_hash(target.resolve()) != after:
            raise DomainError("revision_conflict", "Managed file changed before its result was recorded")
        with self._receipts() as receipts:
            receipts.record_progress(receipt_id, ApplyReceipts.progress_key(change.resource), {"verified": True, "after_hash": after})
