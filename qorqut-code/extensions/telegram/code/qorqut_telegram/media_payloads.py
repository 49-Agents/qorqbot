from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import time

from qorqut.private_files import fsync_directory, require_private_directory
from qorqut_operations.contracts import DomainError, canonical_bytes, plain
from qorqut_system import anchored_files
from . import store
from .media_schema import MAX_BYTES, OPERATION_NAME, STATES, TABLE

LOGGER = logging.getLogger(__name__)
DIRECTORY = "outbound-media"
INTEGRITY = {"payload_missing": "The sealed snapshot is missing; it is never recreated from the source",
             "payload_unsafe": "The sealed snapshot is not a private regular file of this service",
             "payload_corrupt": "The sealed snapshot no longer matches its recorded size and hash"}
_REQUEST = f"SELECT * FROM {TABLE} WHERE installation_id=? AND principal_id=? AND operation_name='{OPERATION_NAME}' AND request_key=?"
_ABANDONED = "state='staging' AND expires_at<=? AND lease_expires_at<=?"
_DUE = "state='deleting' AND (next_cleanup_at IS NULL OR next_cleanup_at<=?)"
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


class _Stop(Exception):
    """Ends a staging attempt; ``public`` is what the caller sees."""

    def __init__(self, code, message, public=None):
        super().__init__(message)
        self.code, self.message, self.public = code[:64], message[:500], public or DomainError(code[:64], message[:500])


@dataclass(frozen=True)
class OpenPayload:
    """``metadata``: payload_id, filename, send_as, size, sha256 and validated (what ``validate_snapshot`` returned)."""

    stream: io.BufferedReader
    metadata: dict


def _invalid(message):
    return DomainError("validation_error", message)


def _integrity(code):
    return DomainError(code, INTEGRITY[code])


def validate_filename(name):
    try:
        size = len(name.encode("utf-8")) if isinstance(name, str) else 0
    except UnicodeEncodeError:
        size = 0
    if not 1 <= size <= 255 or name in (".", "..") or any(mark in name for mark in '/\\"'):
        raise _invalid("The filename must be a basename of 1-255 UTF-8 bytes without a slash, backslash or double quote")
    if store.splits_line(name):
        raise _invalid("The filename must not contain control or line-break characters")
    return name


def _require_document_access(*, copy):
    if not anchored_files.private_entry_supported():
        raise DomainError("source_unsupported", "This system cannot safely check the private file snapshot without following links")
    if copy and not anchored_files.supported():
        raise DomainError("source_unsupported", "This system cannot safely open an outbound file without following symbolic links")


def _storage_error(exc):
    return _Stop("storage_error", f"The snapshot could not be stored ({errno.errorcode.get(exc.errno, 'OSError')})")


def _identity(source):
    try:
        info = os.fstat(source.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _problem(info, size):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        return "payload_unsafe"
    return "payload_corrupt" if info.st_size != size else None


def _snapshot_problem(directory, row):
    """By metadata alone: only dispatch hashes the bytes."""
    try:
        return _problem(os.stat(row["storage_name"] + ".media", dir_fd=directory, follow_symlinks=False), row["size_bytes"])
    except FileNotFoundError:
        return "payload_missing"
    except OSError:
        return "payload_unsafe"


def _remove(name, directory):
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        return False
    return True


def _view(row):
    return {"payload_id": row["id"], "source_binding": row["source_binding_json"], "validated": row["metadata_json"],
            **{key: row[key] for key in (
                "state", "installation_id", "principal_id", "request_key", "arguments_hash", "expected_sha256", "filename", "send_as",
                "size_bytes", "sha256", "created_at", "sealed_at", "expires_at", "message_id", "outbox_id", "attached_at",
                "failure_code", "error_code", "revision")}}


def _update(uow, row, **changes):
    return store.change(uow, TABLE, row, **changes)


def _get(uow, payload_id):
    return uow.repository(TABLE).get(payload_id)


def _count(uow, where, *args, what="count(*)"):
    return store.scalar(uow, f"SELECT {what} FROM {TABLE} p WHERE {where}", *args)


def _usage(uow, now):
    """``(running copies, undelivered payloads, reserved bytes)``."""
    return (_count(uow, "state='staging' AND lease_expires_at>?", now),
            _count(uow, "p.state IN ('staging','ready') OR (p.state='attached' AND EXISTS (SELECT 1 FROM telegram_outbox o "
                   f"WHERE o.id=p.outbox_id AND o.state IN {store.OPEN_STATES}))"),
            _count(uow, "state!='deleted'", what="COALESCE(SUM(reserved_bytes),0)"))


class MediaPayloads:
    """No path, storage name or byte leaves this class except through ``open_payload``."""

    TOTAL_BYTES = 1 << 30
    MAX_PENDING = 50
    MAX_COPIES = 2
    RETENTION_SECONDS = 24 * 3600
    LEASE_SECONDS = 300.0
    COPY_SECONDS = 240.0  # below the lease, so that a valid lease means a copy that may still be running
    CHUNK_BYTES = 1 << 20
    CLAIM_BATCH = 25
    CLEANUP_BACKOFF = (30, 120, 600, 1800, 3600)

    def __init__(self, bridge, *, monotonic=time.monotonic):
        self.bridge = bridge
        self.monotonic = monotonic

    def stage(self, *, principal_id, request_key, arguments_hash, source_binding, expected_sha256, filename, send_as, opener,
              validate_snapshot, source_kind=None, existing_request=False):
        """Call it outside any transaction. ``opener()`` is a context manager of a binary source, ``validate_snapshot`` returns JSON
        metadata. A repeated key never opens the source again and a failed one is spent."""
        if not isinstance(principal_id, str) or not 1 <= len(principal_id) <= 100:
            raise _invalid("principal_id is required")
        if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 200 or "\0" in request_key:
            raise _invalid("The request key must contain 1-200 characters")
        for name, value in (("arguments_hash", arguments_hash), ("expected_sha256", expected_sha256)):
            if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
                raise _invalid(f"{name} must be 64 lowercase hexadecimal characters")
        if send_as not in MAX_BYTES:
            raise _invalid("send_as must be document or photo")
        validate_filename(filename)
        try:
            binding = plain(source_binding)
            size = len(canonical_bytes(binding))
        except (TypeError, ValueError):
            raise _invalid("source_binding must be plain JSON") from None
        if not isinstance(binding, dict) or size > 8192:
            raise _invalid("source_binding must be a JSON object of at most 8192 bytes")
        if not callable(opener) or not callable(validate_snapshot):
            raise _invalid("opener and validate_snapshot must be callable")
        if source_kind == "document":
            _require_document_access(copy=not existing_request)
        manifest = {"arguments_hash": arguments_hash, "source_binding_json": binding, "expected_sha256": expected_sha256,
                    "filename": filename, "send_as": send_as}
        with self._directory(create=True) as directory:
            self._reap()
            deadline = self.monotonic() + self.COPY_SECONDS
            row, new = self._reserve(principal_id, request_key, manifest, source_kind)
            if new:
                return self._copy(directory, row, opener, validate_snapshot, deadline)
            problem = _snapshot_problem(directory, row)
            if problem:
                raise _integrity(problem)
            return _view(row)

    def _reserve(self, principal_id, request_key, manifest, source_kind):
        """``(row, whether it is new)``."""
        now = self.bridge.now()
        with self.bridge.write("media.reserve") as uow:
            installation = uow.repository("installation").get("service")
            if not installation:
                raise DomainError("binding_invalid", "The installation record is missing")
            row = store.decode(store.first(uow, _REQUEST, installation["installation_id"], principal_id, request_key))
            if row is not None:
                return self._repeated(row, manifest, now), False
            if source_kind == "document":
                _require_document_access(copy=True)
            limit = MAX_BYTES[manifest["send_as"]]
            copies, pending, reserved = _usage(uow, now)
            for full, name, message in (
                    (copies >= self.MAX_COPIES, "concurrent_copies", "Two files are already being copied; retry shortly"),
                    (pending >= self.MAX_PENDING, "pending_deliveries", "Too many files are waiting to be delivered"),
                    (reserved + limit > self.TOTAL_BYTES, "stored_bytes", "The outbound file storage is full")):
                if full:
                    raise DomainError("capacity_exceeded", message, retryable=True, details={"limit": name})
            return uow.repository(TABLE).insert({
                "id": secrets.token_hex(16), "storage_name": secrets.token_hex(16), "installation_id": installation["installation_id"],
                "principal_id": principal_id, "operation_name": OPERATION_NAME, "request_key": request_key, **manifest,
                "max_bytes": limit, "reserved_bytes": limit, "state": "staging", "lease_owner": secrets.token_hex(16),
                "lease_expires_at": store.plus(now, self.LEASE_SECONDS), "expires_at": store.plus(now, self.RETENTION_SECONDS),
                "created_at": now, "updated_at": now}), True

    @staticmethod
    def _repeated(row, manifest, now):
        if canonical_bytes({key: row[key] for key in manifest}) != canonical_bytes(manifest):
            raise DomainError("idempotency_conflict", "This idempotency key was already used for a different file request")
        if row["state"] in ("ready", "attached"):
            return row
        if row["state"] == "staging" and row["lease_expires_at"] > now:
            raise DomainError("busy", "This file is still being copied; retry with the same idempotency key", retryable=True)
        # An attempt that a crash abandoned is spent; its record and bytes stay until ``expires_at``.
        code = "interrupted" if row["state"] == "staging" else row["failure_code"]
        if code:
            raise DomainError("staging_failed", f"This file request failed earlier ({code}); use a new idempotency key",
                              details={"failure_code": code})
        raise DomainError("payload_unavailable", "The snapshot for this idempotency key was already removed; use a new key")

    def _copy(self, directory, row, opener, validate_snapshot, deadline):
        part = row["storage_name"] + ".part"
        try:
            try:
                size = self._copy_source(directory, part, row, opener, deadline)
                self._check_deadline(deadline)
                metadata = self._validate(directory, part, row, size, validate_snapshot)
                self._check_deadline(deadline)
                os.rename(part, row["storage_name"] + ".media", src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            except OSError as exc:
                raise _storage_error(exc) from exc
            return self._seal(row, size, metadata, deadline)
        except _Stop as stop:
            self._abandon(row, stop)
            raise stop.public from None
        except BaseException:
            self._abandon(row, _Stop("interrupted", "The copy was interrupted"))
            raise

    def _check_deadline(self, deadline):
        if self.monotonic() > deadline:
            raise _Stop("timeout", "Staging the file took too long; the request is spent, use a new idempotency key")

    def _copy_source(self, directory, part, row, opener, deadline):
        """An OSError from here is about the copy: every failure of the source is a ``_Stop``."""
        limit, digest, total = row["max_bytes"], hashlib.sha256(), 0
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            try:
                with opener() as source:
                    before = _identity(source)
                    while chunk := source.read(min(self.CHUNK_BYTES, limit + 1 - total)):
                        total += len(chunk)
                        if total > limit:
                            raise _Stop("source_too_large", f"The file is larger than the {limit} byte limit for {row['send_as']}")
                        digest.update(chunk)
                        view = memoryview(chunk)
                        try:
                            while view:
                                view = view[os.write(fd, view):]
                        except OSError as exc:
                            raise _storage_error(exc) from exc
                        self._check_deadline(deadline)
                    if chunk is None:
                        raise _Stop("source_unreadable", "The file could not be read")
                    after = _identity(source)
            except _Stop:
                raise
            except Exception as exc:
                known = exc if isinstance(exc, DomainError) else None
                raise _Stop("source_unreadable", known and known.message or "The file could not be read", known) from None
            if before != after:
                raise _Stop("source_changed", "The file changed while it was being copied")
            if total == 0:
                raise _Stop("source_empty", "The file is empty")
            if digest.hexdigest() != row["expected_sha256"]:
                raise _Stop("hash_mismatch", "The file does not match expected_sha256")
            os.fsync(fd)
        finally:
            os.close(fd)
        return total

    def _validate(self, directory, part, row, size, validate_snapshot):
        with os.fdopen(os.open(part, _READ, dir_fd=directory), "rb") as stream:
            try:
                metadata = validate_snapshot(stream, send_as=row["send_as"], size=size, filename=row["filename"])
            except DomainError as exc:
                raise _Stop(exc.code, exc.message or "The file failed validation", exc) from None
            except Exception:
                raise _Stop("validation_failed", "The file failed validation") from None
        info = os.stat(part, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size or info.st_nlink != 1:
            raise _Stop("source_changed", "The snapshot changed while it was being validated")
        try:
            metadata = plain(metadata)
            length = len(canonical_bytes(metadata))
        except (TypeError, ValueError):
            raise _Stop("invalid_metadata", "The validation result is not plain JSON") from None
        if not isinstance(metadata, dict) or length > 4096:
            raise _Stop("invalid_metadata", "The validation result must be a JSON object of at most 4096 bytes")
        return metadata

    def _seal(self, row, size, metadata, deadline):
        digest = row["expected_sha256"]
        try:
            with self.bridge.write("media.seal") as uow:
                now = self.bridge.now()
                self._check_deadline(deadline)
                current = _get(uow, row["id"])
                problem = None
                if current is None or (current["state"], current["lease_owner"]) != ("staging", row["lease_owner"]):
                    problem = "lost its lease before it was sealed"
                elif current["lease_expires_at"] <= now:
                    problem = "outlived its lease and was not sealed"
                if problem:
                    raise _Stop("lost_lease", f"The file copy {problem}; the request is spent, use a new idempotency key")
                return _view(_update(uow, current, state="ready", size_bytes=size, sha256=digest, metadata_json=metadata, sealed_at=now,
                                     reserved_bytes=size, lease_owner=None, lease_expires_at=None))
        except _Stop:
            raise
        except Exception:
            # The commit may have happened all the same: the row decides.
            try:
                with self.bridge.read() as uow:
                    current = _get(uow, row["id"])
            except Exception:
                current = None
            if current and current["state"] in ("ready", "attached") and current["sha256"] == digest:
                return _view(current)
            raise

    def _abandon(self, row, stop):
        """Best effort, recovery does the rest; a sealed snapshot is never removed here."""
        try:
            with self.bridge.write("media.abandon") as uow:
                current = _get(uow, row["id"])
                if current["state"] == "staging" and current["lease_owner"] == row["lease_owner"]:
                    current = self._fail(uow, current, stop.code, stop.message)
            if current["state"] == "deleting":
                self._finish(row["id"])
            elif current["state"] == "deleted":
                self._unlink(row["storage_name"])
        except Exception:
            LOGGER.warning("A failed Telegram file copy could not be cleaned up yet; recovery will retry")

    @staticmethod
    def _fail(uow, row, code, message):
        return _update(uow, row, state="deleting", failure_code=code, failure_message=message, cleanup_reason="failed",
                       lease_owner=None, lease_expires_at=None, next_cleanup_at=None)

    def _reap(self):
        now = self.bridge.now()
        try:
            with self.bridge.read() as uow:
                due = _count(uow, f"({_ABANDONED}) OR ({_DUE})", now, now, now)
            if due:
                self._claim_abandoned(now)
                self._finish_due(now)
        except Exception:
            LOGGER.warning("Telegram file payload reaping failed; the request continues")

    def _claim_abandoned(self, now):
        """Only past both the retention and the lease of an attempt."""
        with self.bridge.write("media.expire") as uow:
            stale = store.query(uow, f"SELECT * FROM {TABLE} WHERE {_ABANDONED} ORDER BY expires_at, id", now, now)
            for row in stale:
                self._fail(uow, row, "interrupted", "The earlier copy was interrupted")
        return len(stale)

    def _finish_due(self, now):
        with self.bridge.read() as uow:
            rows = store.query(uow, f"SELECT id FROM {TABLE} WHERE {_DUE} ORDER BY created_at LIMIT 200", now)
        return sum(self._finish(row["id"]) for row in rows)

    def _finish(self, payload_id):
        """Returns whether the payload is deleted."""
        with self.bridge.read() as uow:
            row = _get(uow, payload_id)
        if row is None or row["state"] != "deleting":
            return row is not None and row["state"] == "deleted"
        detail = None
        try:
            self._unlink(row["storage_name"])
        except DomainError:
            detail = "unsafe_directory"
        except OSError as exc:
            detail = errno.errorcode.get(exc.errno, "OSError")
        now, attempts = self.bridge.now(), row["cleanup_attempts"]
        changes = {"state": "deleted", "reserved_bytes": 0, "deleted_at": now, "next_cleanup_at": None, "error_code": None,
                   "error_message": None, "error_at": None}
        if detail:
            delay = self.CLEANUP_BACKOFF[min(attempts, len(self.CLEANUP_BACKOFF) - 1)]
            changes = {"cleanup_attempts": attempts + 1, "next_cleanup_at": store.plus(now, delay), "error_code": "cleanup_failed",
                       "error_message": f"The snapshot could not be removed ({detail})", "error_at": now}
        try:
            with self.bridge.write("media.cleanup_error" if detail else "media.deleted") as uow:
                current = _get(uow, payload_id)
                if current["state"] == "deleting":
                    _update(uow, current, **changes)
        except DomainError as exc:
            if exc.code != "revision_conflict":
                raise
        return detail is None

    def _unlink(self, storage_name):
        try:
            with self._directory() as directory:
                for suffix in (".part", ".media"):
                    _remove(storage_name + suffix, directory)
                os.fsync(directory)
        except DomainError as exc:
            if exc.code != "payload_missing":
                raise

    def inspect(self, uow, payload_id):
        row = _get(uow, payload_id)
        if row is None:
            raise DomainError("not_found", "The file payload does not exist")
        return _view(row)

    def find(self, uow, principal_id, request_key):
        installation = uow.repository("installation").get("service")
        row = installation and store.first(uow, _REQUEST, installation["installation_id"], principal_id, request_key)
        return _view(store.decode(row)) if row else None

    def for_message(self, uow, message_id):
        row = store.first(uow, f"SELECT * FROM {TABLE} WHERE message_id=?", message_id)
        return _view(store.decode(row)) if row else None

    def attach(self, uow, payload_id, *, message_id, outbox_id):
        """In the caller's write unit; the same pair again changes nothing."""
        uow.require_write()
        row = _get(uow, payload_id)
        if row is None:
            raise DomainError("not_found", "The file payload does not exist")
        if row["state"] == "attached":
            if (row["message_id"], row["outbox_id"]) != (message_id, outbox_id):
                raise DomainError("payload_attached", "The file payload is already attached to another delivery")
            return _view(row)
        if row["state"] != "ready":
            raise DomainError("payload_unavailable", f"The file payload is {row['state']} and cannot be attached")
        outbox, message, agent = store.outbox(uow, outbox_id), store.message(uow, message_id), row["principal_id"]
        envelope = outbox and outbox["payload_json"]
        if (not outbox or not message or message["outbox_id"] not in (None, outbox_id)
                or (outbox["message_id"], outbox["source_kind"], outbox["kind"], outbox["agent_id"], message["direction"], message["agent_id"])
                != (message_id, store.AGENT_FILE_SOURCE, row["send_as"], agent, "outbound", agent)
                or envelope != {"version": 1, "payload_id": payload_id} or type(envelope["version"]) is not int):
            raise DomainError("payload_mismatch", "The delivery does not match the file payload")
        if outbox["state"] != "queued":
            raise DomainError("payload_mismatch", "A file payload attaches only to a queued delivery")
        return _view(_update(uow, row, state="attached", message_id=message_id, outbox_id=outbox_id, attached_at=self.bridge.now()))

    @contextmanager
    def open_payload(self, payload_id):
        with self.bridge.read() as uow:
            row = _get(uow, payload_id)
        if row is None or row["state"] not in ("ready", "attached"):
            raise DomainError("payload_unavailable", f"The file payload is {row['state']}" if row else "The file payload does not exist")
        try:
            with self._directory() as directory:
                problem = _snapshot_problem(directory, row)
                fd = None if problem else os.open(row["storage_name"] + ".media", _READ | os.O_NONBLOCK, dir_fd=directory)
        except OSError:
            problem = "payload_unsafe"
        if problem:
            raise _integrity(problem)
        with os.fdopen(fd, "rb") as stream:
            problem = _problem(os.fstat(fd), row["size_bytes"])
            if problem:
                raise _integrity(problem)
            before, digest = _identity(stream), hashlib.sha256()
            while chunk := stream.read(self.CHUNK_BYTES):
                digest.update(chunk)
            if digest.hexdigest() != row["sha256"] or _identity(stream) != before:
                raise _integrity("payload_corrupt")
            stream.seek(0)
            yield OpenPayload(stream, {"payload_id": row["id"], "filename": row["filename"], "send_as": row["send_as"],
                                       "size": row["size_bytes"], "sha256": row["sha256"], "validated": row["metadata_json"]})

    def recover(self):
        now = self.bridge.now()
        # Every stored time sorts before "9", so no deletion waits for its backoff here.
        return {"stale_staging": self._claim_abandoned(now), "deleted": self._finish_due("9"),
                "orphans_removed": self._remove_orphans(), "flagged": self._flag_integrity(now)}

    def sweep(self):
        """An open delivery is never claimed."""
        now = self.bridge.now()
        result = {"stale_staging": self._claim_abandoned(now)}
        with self.bridge.write("media.claim") as uow:
            claims = {
                "expired": store.query(uow, f"SELECT * FROM {TABLE} WHERE state='ready' AND expires_at<=? ORDER BY expires_at, id LIMIT ?",
                                       now, self.CLAIM_BATCH),
                "delivered": store.query(
                    uow, f"SELECT p.* FROM {TABLE} p JOIN telegram_outbox o ON o.id=p.outbox_id WHERE p.state='attached' "
                    "AND o.state IN ('sent','failed','cancelled') AND iif(o.state='sent', COALESCE(o.sent_at,o.updated_at), o.updated_at)<=? "
                    "ORDER BY o.updated_at, p.id LIMIT ?", store.plus(now, -self.RETENTION_SECONDS), self.CLAIM_BATCH)}
            for reason, rows in claims.items():
                result[reason] = len(rows)
                for row in rows:
                    _update(uow, row, state="deleting", cleanup_reason=reason)
        return {**result, "deleted": self._finish_due(now)}

    def _remove_orphans(self):
        removed = 0
        try:
            with self._directory() as directory:
                # Listed before the rows are read, so that a file of a newer reservation is not taken for an orphan.
                names = [name for name in os.listdir(directory) if re.fullmatch(r"[0-9a-f]{32}\.(part|media)", name)]
                with self.bridge.read() as uow:
                    live = {row["storage_name"]: row["state"] for row in store.query(
                        uow, f"SELECT storage_name, state FROM {TABLE} WHERE state!='deleted'")}
                for name in names:
                    base, suffix = name.split(".")
                    if live.get(base) != "staging" and (base not in live or suffix == "part"):
                        removed += _remove(name, directory)
                if removed:
                    os.fsync(directory)
        except DomainError as exc:
            if exc.code not in INTEGRITY:
                raise
        return removed

    def _flag_integrity(self, now):
        with self.bridge.read() as uow:
            rows = store.query(uow, f"SELECT * FROM {TABLE} WHERE state IN ('ready','attached')")
        try:
            with self._directory() as directory:
                problems = [_snapshot_problem(directory, row) for row in rows]
        except DomainError as exc:
            problems = [exc.code] * len(rows)
        for row, code in zip(rows, problems):
            if code == row["error_code"] or code is None and row["error_code"] not in INTEGRITY:
                continue
            with self.bridge.write("media.flag") as uow:
                current = _get(uow, row["id"])
                if current["state"] in ("ready", "attached"):
                    _update(uow, current, error_code=code, error_at=now if code else None, error_message=INTEGRITY.get(code))
        return sum(code is not None for code in problems)

    def status(self, uow=None):
        if uow is None:
            with self.bridge.read() as unit:
                return self.status(unit)
        states = {row["state"]: row["n"] for row in store.query(uow, f"SELECT state, count(*) n FROM {TABLE} GROUP BY state")}
        copies, pending, reserved = _usage(uow, self.bridge.now())
        last = store.first(uow, f"SELECT error_code FROM {TABLE} WHERE error_code IS NOT NULL ORDER BY error_at DESC LIMIT 1")
        return {"payloads": {state: states.get(state, 0) for state in STATES},
                "reserved_bytes": reserved, "limit_bytes": self.TOTAL_BYTES, "pending_deliveries": pending, "limit_pending": self.MAX_PENDING,
                "active_copies": copies, "limit_copies": self.MAX_COPIES,
                "cleanup_errors": _count(uow, "state='deleting' AND error_code IS NOT NULL"),
                "cleanup_attempts": _count(uow, "state='deleting'", what="COALESCE(SUM(cleanup_attempts),0)"),
                "unavailable_snapshots": _count(uow, "state IN ('ready','attached') AND error_code IS NOT NULL"),
                "last_error_code": last and last["error_code"]}

    @contextmanager
    def _directory(self, *, create=False):
        """The descriptor through which every file is reached, so a swapped path cannot redirect it. A directory that cannot be used
        is refused with what that means for a snapshot in it."""
        def refusal(code="payload_unsafe"):
            return DomainError("invalid_configuration", "The private media directory is unavailable") if create else _integrity(code)
        state = Path(self.bridge.wall_state_dir())
        root = state / DIRECTORY
        if not create and not os.path.lexists(state):
            raise refusal("payload_missing")
        try:
            require_private_directory(state, create=create)
            if create:
                from .bridge import require_unversioned
                runtime = getattr(self.bridge, "runtime", None)
                require_unversioned(state, getattr(runtime, "root", None), getattr(runtime, "workspace", None))
        except DomainError:
            raise refusal() from None
        if not os.path.lexists(root):
            if not create:
                raise refusal("payload_missing")
            try:
                os.mkdir(root, 0o700)
                os.chmod(root, 0o700)
                fsync_directory(state)
            except FileExistsError:
                pass
        try:
            fd = os.open(root, _READ | os.O_DIRECTORY)
        except OSError:
            raise refusal() from None
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise refusal()
            yield fd
        finally:
            os.close(fd)
