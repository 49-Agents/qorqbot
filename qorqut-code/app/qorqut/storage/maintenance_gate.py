"""The row ``maintenance_state``/``service`` alone closes writes. The record beside it counts only while it fits that row."""
import argparse
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import sys
from uuid import UUID

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.recovery_gate import DatabaseMaintenanceGate, RECOVERY_MESSAGE
from qorqut_system import locks as file_locks, private_files
from qorqut_system.errors import PrivateFileError

from qorqut.service.ownership import InstanceOwnership

from . import backup_notices, backup_place

LOGGER = logging.getLogger(__name__)
RECORD = "maintenance-gate.json"
INCOMPLETE = "restore-incomplete.json"
REHEARSAL_MESSAGE = "Isolated restore rehearsal; original root bindings retained. Do not activate here."
FULL_RESTORE_MESSAGE = "Full isolated restore; original root bindings retained. Do not activate here."
# The environment variable in which the package's launcher names the short command.
LAUNCHER = "QORQBOT_COMMAND"
_REASONS = {RECOVERY_MESSAGE: "backup", REHEARSAL_MESSAGE: "restore", FULL_RESTORE_MESSAGE: "restore"}
# Kind of record: who may have closed, and how far that can have got.
_KINDS = {"backup": (("nightly", "recovery_admin"), ("closing", "established")), "restore": (("restore",), ("finished",))}
_FIELDS = {"schema_version", "kind", "closed_by", "backup_id", "phase", "previous", "row", "refusal", "root", "parts",
           "written_at"}
NEXT = "Start Qorqbot again."
UNFINISHED_COPY = ".incomplete-"  # the folder of a backup that is being made, or was cut off


def known_reason(row):
    """``open``, ``backup``, ``restore``, or ``None`` for what this version does not know."""
    if row is None or row["state"] == "open":
        return "open"
    return _REASONS.get(row["message"]) if row["state"] == "closed" else None


class GateLocks:
    """Both are held by this process."""

    def __init__(self, ownership, recovery):
        self.ownership, self.recovery = ownership, recovery

    def verify(self, paths):
        held = [self.ownership.identity, getattr(self.recovery, "identity", None)]
        try:
            files = [os.lstat(path) for path in (InstanceOwnership(paths).path, LockPaths.under(paths.locks).recovery)]
        except OSError:
            files = []
        if None in held or held != [(info.st_dev, info.st_ino) for info in files]:
            raise DomainError("ownership_lost", "These are not the two locks of this installation")


@contextmanager
def hold(paths):
    ownership = InstanceOwnership(paths).acquire()
    try:
        with _with_recovery(paths, ownership) as locks:
            yield locks
    finally:
        ownership.release()


@contextmanager
def _with_recovery(paths, ownership):
    path = LockPaths.under(paths.locks).recovery
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(file_locks.open_lock(path.parent, path.name)) as recovery:
        try:
            recovery.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            raise DomainError("recovery_in_progress", "A backup or a restore of this installation is running. "
                              "Wait until it has ended.", retryable=True) from None
        yield GateLocks(ownership, recovery)


def _valid(record):
    if not isinstance(record, dict) or set(record) != _FIELDS or record["schema_version"] != 1 or record["kind"] not in _KINDS:
        return False
    closers, phases = _KINDS[record["kind"]]
    row, previous, parts = record["row"], record["previous"], record["parts"]
    return (record["closed_by"] in closers and record["phase"] in phases
            and all(isinstance(record[name], str) and record[name] for name in ("root", "written_at"))
            and all(isinstance(record[name], str | None) for name in ("backup_id", "refusal"))
            and isinstance(parts, list) and all(isinstance(part, str) for part in parts)
            and isinstance(row, dict) and set(row) == {"revision", "updated_at"} and type(row["revision"]) is int
            and row["revision"] > 0 and isinstance(row["updated_at"], str)
            and (previous is None or isinstance(previous, dict) and set(previous) == {"state", "message"}
                 and previous["state"] == "open" and isinstance(previous["message"], str)))


def read_record(paths):
    """``None`` without a file, ``{}`` for one that cannot be trusted."""
    if not os.path.lexists(paths.runtime / RECORD):
        return None
    try:
        record = json.loads(private_files.read_private_file(paths.runtime / RECORD, directory_check=False))
    except (PrivateFileError, OSError, ValueError):
        return {}
    return record if _valid(record) else {}


def write_record(paths, record):
    """The caller holds the locks."""
    if not _valid(record):
        raise DomainError("invalid_configuration", "The maintenance record is incomplete")
    private_files.replace_entry(paths.runtime, RECORD, (json.dumps(record, sort_keys=True) + "\n").encode())
    private_files.sync_folder(paths.runtime)


def _new_record(paths, **fields):
    record = {"schema_version": 1, "previous": None, "refusal": None, "root": str(paths.operations), "parts": [],
              "written_at": utc_now(), **fields}
    write_record(paths, record)
    return record


def remove_record(paths):
    private_files.remove_entry(paths.runtime, RECORD, missing_ok=True)
    private_files.sync_folder(paths.runtime)


def _drop_record(paths):
    """The row is open and saved, so a record that stays fits nothing."""
    try:
        remove_record(paths)
    except (OSError, PrivateFileError) as error:
        LOGGER.warning("The record of an ended closure could not be removed: %r", error)


def fits(record, row):
    """The time counts too: a row that is made again starts at revision 1 again."""
    return bool(record and row is not None and row["state"] == "closed" and known_reason(row) == record["kind"]
                and record["row"] == {"revision": row["revision"], "updated_at": row["updated_at"]})


def _record_of(paths, row):
    """``None`` also when the record is left over from an earlier closing: a version that keeps none may have closed since."""
    record = read_record(paths)
    if (record and row is not None and row["state"] == "closed" and record["root"] == str(paths.operations)
            and not fits(record, row)):
        then = record["row"]
        if row["revision"] > then["revision"] or row["revision"] == then["revision"] and row["updated_at"] >= then["updated_at"]:
            return None
    return record


def unfinished_restore(paths):
    """The name of the first sign of one, or ``None``."""
    for path in sorted(paths.runtime.glob(INCOMPLETE + "*")):
        if path.name == INCOMPLETE or path.name.startswith(INCOMPLETE + ".held-"):
            return path.name
    # The Context restore's journal stays after a good restore, with the phase ``complete``.
    journal = paths.context.parent / f".{paths.context.name}.context-restore.json"
    if os.path.lexists(journal):
        try:
            finished = not journal.is_symlink() and json.loads(journal.read_bytes())["phase"] == "complete"
        except (OSError, ValueError, KeyError, TypeError):
            finished = False
        if not finished:
            return journal.name


def _refuse_unfinished(paths):
    if sign := unfinished_restore(paths):
        raise DomainError("restore_unfinished", "A restore of this installation did not finish. Run the restore again.",
                          details={"sign": sign})


def _require_locks(paths, locks, message):
    if type(locks) is not GateLocks:
        raise DomainError("invalid_configuration", message)
    locks.verify(paths)


def record_finished_restore(paths, *, backup_id, original_root, parts, locks=None):
    """Opens nothing. Without the caller's ``GateLocks`` both locks are taken here."""
    if locks is None:
        with hold(paths) as locks:
            return record_finished_restore(paths, backup_id=backup_id, original_root=original_root, parts=parts, locks=locks)
    _require_locks(paths, locks, "A finished restore is recorded only under the installation's two locks")
    if str(UUID(str(backup_id))) != backup_id:
        raise DomainError("validation_error", "A finished restore names its backup by a canonical UUID")
    if str(original_root) != str(paths.operations):
        raise DomainError("restore_other_root", "This backup belongs to another folder. A copy in this folder stays closed.",
                          details={"original": str(original_root)})
    _refuse_unfinished(paths)
    row = _saved_row(paths.database)
    if known_reason(row) != "restore":
        raise DomainError("gate_record_mismatch", "Writes of this installation were not closed by a restore")
    return _new_record(paths, kind="restore", closed_by="restore", backup_id=backup_id, phase="finished",
                       row={"revision": row["revision"], "updated_at": row["updated_at"]}, parts=[str(part) for part in parts])


def _read(database, query):
    try:
        with closing(sqlite3.connect(Path(database).resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            return [dict(row) for row in connection.execute(query)]
    except (OSError, sqlite3.Error) as error:
        raise DomainError("invalid_database", "The operational database cannot be read") from error


def _saved_row(database):
    return next(iter(_read(database, "SELECT * FROM maintenance_state WHERE id='service'")), None)


_COUNT_CLAIMS = "SELECT COUNT(*) AS claims FROM resource_claims"


def _claims(database):
    return _read(database, _COUNT_CLAIMS)[0]["claims"]


def _refuse_claims(claims):
    """For a restored copy only: after a cut-off backup the next start finishes them."""
    if claims:
        raise DomainError("effects_in_progress", "The restored data holds unfinished file changes, which a good backup never "
                          "does. Restore the backup again.", details={"claims": claims})


def judge(paths, row, *, not_from_a_backup=False):
    """The record that allows the row to be opened, ``None`` for a version that wrote none; else raises."""
    _refuse_unfinished(paths)
    reason, record, here = known_reason(row), _record_of(paths, row), str(paths.operations)
    if reason is None:
        raise DomainError("maintenance_reason_unknown", "Writes are closed for a reason that this version does not know. "
                          "Nothing was changed.", details={"state": row["state"], "message": row["message"]})
    if reason == "restore" and (not record or record["kind"] != "restore"):
        raise DomainError("restore_rehearsal", "This is a restored copy that was not recorded as finished. It stays closed.")
    if not record:
        if not_from_a_backup:
            return None
        raise DomainError("gate_record_missing", (
            "This installation has no record of why it is closed. It was probably closed by a backup of an older version. "
            "Qorqbot cannot see whether its database file was copied here out of a backup. If it was, do not open it: restore "
            "the backup instead. If it was not, run the command again with --database-not-from-a-backup."))
    if record["kind"] == "restore" and record["root"] != here:
        raise DomainError("restore_other_root", "This restore belongs to another folder. A copy in this folder stays closed.",
                          details={"original": record["root"]})
    if record["root"] != here or not fits(record, row):
        raise DomainError("gate_record_mismatch", "The database file is not the one that Qorqbot closed. It was replaced by hand. "
                          "Restore a backup. " + backup_notices.GUIDE)
    return record


def _open_gate(paths, database, locks, *, not_from_a_backup=False):
    _require_locks(paths, locks, "The gate is opened only under the installation's two locks")
    with database.transaction(operation="maintenance.open") as uow:
        gate = uow.repository("maintenance_state")
        row = gate.get("service")
        kind = known_reason(row)
        if kind == "open":
            return {"state": "already_open", "next": NEXT}
        record = judge(paths, row, not_from_a_backup=not_from_a_backup)
        claims = uow.connection.execute(_COUNT_CLAIMS).fetchone()[0]
        if kind == "restore":
            _refuse_claims(claims)
        cut_off = record if kind == "backup" else None
        # Exactly as it was before the window: without a row where there was none.
        before = cut_off["previous"] if cut_off else {"state": "open", "message": ""}
        if before is None:
            gate.delete("service", expected_revision=row["revision"])
        else:
            gate.update("service", dict(before), expected_revision=row["revision"])
        if cut_off:
            backup_notices.remember_cut_off(uow, paths, cut_off, version=database.assembly.target.version)
    _drop_record(paths)
    return {"state": "opened", "kind": kind, **{name: record and record[name] for name in ("closed_by", "backup_id", "phase")},
            "unfinished_changes": claims, "next": NEXT}


class RecordedGate(DatabaseMaintenanceGate):
    """The record is on the disk whenever the row is closed. ``window`` is ``(closed_by, backup_id)`` of the next closing."""

    def __init__(self, database, paths):
        super().__init__(database)
        self.paths, self.window, self._record = paths, ("recovery_admin", None), None

    def closing(self, closure):
        closed_by, backup_id = self.window
        self._record = _new_record(
            self.paths, kind="backup", closed_by=closed_by, backup_id=backup_id, phase="closing",
            previous={"state": "open", "message": closure.previous["message"]} if closure.previous else None,
            row={"revision": closure.revision, "updated_at": closure.updated_at})

    def established(self, closure):
        if closure.revision is not None:
            self._record = {**self._record, "phase": "established"}
            write_record(self.paths, self._record)

    def restore(self, closure):
        super().restore(closure)
        if closure.revision is not None:
            self._record = None
            _drop_record(self.paths)


def _remove_unfinished_copies(paths):
    """Needs both locks. No other folder is looked at: others may be using it."""
    place = paths.runtime / "backups"
    if not os.path.lexists(place):
        return
    try:
        if any(path.is_symlink() for path in (place, *place.parents)):
            raise OSError("the path crosses a symbolic link")
        with closing(private_files.open_folder(place)) as folder:
            for name in sorted(private_files.list_entries(folder)):
                if name.startswith(UNFINISHED_COPY):
                    try:
                        if not stat.S_ISDIR(private_files.stat_entry(folder, name).st_mode):
                            raise OSError("it is not a folder")
                        private_files.remove_tree(folder, name)
                        LOGGER.info("Removed the unfinished copy that a cut-off backup left: %s", place / name)
                    except (OSError, PrivateFileError) as error:
                        LOGGER.warning("The unfinished copy of a backup stays: %s (%s)", place / name, error)
    except (OSError, PrivateFileError) as error:
        LOGGER.warning("The backup folder was not searched for unfinished copies: %s (%s)", place, error)


def reopen_after_cut_off(paths, database, ownership):
    """The caller owns the instance. Returns the record of the backup whose closure was undone, or ``None``."""
    row = _saved_row(database.path)
    if known_reason(row) == "open":
        if read_record(paths) is not None:
            _drop_record(paths)
        return None
    record = _record_of(paths, row)
    if known_reason(row) != "backup" or not record or record["kind"] != "backup":
        return None
    database.open_existing()
    with _with_recovery(paths, ownership) as locks:
        _open_gate(paths, database, locks)
        _remove_unfinished_copies(paths)
    LOGGER.warning("The last backup was cut off; its closure of writes was undone (%s, %s, %s)", record["closed_by"],
                   record["backup_id"] or "no backup chosen yet", record["phase"])
    return record


def _refusal(paths, row):
    try:
        judge(paths, row)
        if known_reason(row) == "restore":
            _refuse_claims(_claims(paths.database))
    except DomainError as error:
        return error


def describe(paths):
    row = _saved_row(paths.database)
    reason = known_reason(row)
    result = {"state": row["state"] if row else "open", "reason": reason}
    if notices := backup_notices.stored(_read(paths.database, backup_notices.ROWS)):
        result["notices"] = [notice["text"] for notice in notices]
    if place := backup_place.told(paths):
        result["backup_place"] = place
    if reason != "open":
        if record := _record_of(paths, row):
            result |= {name: record[name] for name in ("closed_by", "backup_id", "phase", "refusal", "written_at")}
        if refused := _refusal(paths, row):
            result["refused"] = {"code": refused.code, "message": refused.message}
        result["advice"] = advice(paths)
    return result


def open_command(paths):
    if launcher := os.environ.get(LAUNCHER):
        return launcher + " reopen"
    return shlex.join([sys.executable, "-B", "-m", "qorqut.storage.maintenance_gate", "--instance-root", str(paths.instance_root),
                       "open"])


def advice(paths):
    """``None`` when it is open."""
    row = _saved_row(paths.database)
    reason = known_reason(row)
    if reason == "open":
        return None
    refused = _refusal(paths, row)
    if refused is None and reason == "backup":
        return ("A backup is running, or the last one was cut off. Your data was not changed. If Qorqbot is stopped, its next "
                "start ends this by itself.")
    # Without a record the command helps: it then says what has to be answered first.
    if refused is not None and refused.code != "gate_record_missing":
        return "Qorqbot is closed and cannot be opened as it is. " + refused.message
    why = ("The restore is complete. Qorqbot stays closed until you open it." if reason == "restore" else
           "Qorqbot is closed, probably by a backup of an older version that did not finish.")
    return f"{why} Make sure that Qorqbot is stopped, then run:\n{open_command(paths)}\nAfter that, start Qorqbot again."


def _store(paths, extensions_config):
    from qorqut.bootstrap.legacy_selection import effective_selection
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import installed_selection
    from qorqut.service.changes import ChangeFeed
    selection = installed_selection() if extensions_config is None else effective_selection(extensions_config)
    return open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))


def main(argv=None):
    from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
    parser = argparse.ArgumentParser(description="Show or end the closed state of a stopped Qorqbot installation.")
    parser.add_argument("command", choices=["status", "open"])
    add_instance_arguments(parser)
    parser.add_argument("--extensions-config", type=Path, help="JSON file of the trusted extension selection")
    parser.add_argument("--database-not-from-a-backup", action="store_true",
                        help="open only: say that the database file was not copied here out of a backup")
    options = parser.parse_args(argv)
    answered = options.database_not_from_a_backup
    if answered and options.command == "status":
        parser.error("--database-not-from-a-backup belongs to open only")
    try:
        paths = instance_paths_from_arguments(options, required=())
        if options.command == "status":
            result = describe(paths)
        else:
            with hold(paths) as locks, closing(_store(paths, options.extensions_config)) as database:
                result = _open_gate(paths, database, locks, not_from_a_backup=answered)
        answer = {"ok": True, "result": result}
    except DomainError as error:
        answer = {"ok": False, "error": error.to_dict()}
    except (OSError, ValueError, sqlite3.Error) as error:
        answer = {"ok": False, "error": {"code": "invalid_request", "message": str(error)}}
    sys.stdout.write(json.dumps(answer) + "\n")
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
