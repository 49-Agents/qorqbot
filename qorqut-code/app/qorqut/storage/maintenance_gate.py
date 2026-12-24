"""Why an installation's writes are closed, and the one supported way to open them again while Qorqbot is stopped.

    python -m qorqut.storage.maintenance_gate --instance-root ROOT status
    python -m qorqut.storage.maintenance_gate --instance-root ROOT open

The row ``maintenance_state``/``service`` alone decides whether writes are closed. This module keeps a private file beside the
store, ``.runtime/maintenance-gate.json``, that says who closed it, for which backup and how far that got. The file never opens
anything by itself: it counts only while it fits the row it was written for (``fits``), so a file left over from another window
is worth nothing. It is not a column of the row because a start compares the stored tables exactly, and an earlier version must
still start on this store.

``open`` takes the two locks a running Qorqbot and a recovery window take (``GateLocks``), refuses everything it cannot prove
and changes nothing until its last step, one transaction at the revision it checked. A backup window only ever reads the live
data, so its closure can be undone. A restore's closure is undone only once the restore has recorded itself as finished, at its
original place (``record_finished_restore``). An unknown state or text is never opened.
"""

from __future__ import annotations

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
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.recovery_gate import DatabaseMaintenanceGate, RECOVERY_MESSAGE
from qorqut_system import locks as file_locks, private_files
from qorqut_system.errors import PrivateFileError

from qorqut.instance_paths import InstancePaths
from qorqut.service.ownership import InstanceOwnership

from . import backup_notices, backup_place

LOGGER = logging.getLogger(__name__)
RECORD = "maintenance-gate.json"
REHEARSAL_MESSAGE = "Isolated restore rehearsal; original root bindings retained. Do not activate here."
FULL_RESTORE_MESSAGE = "Full isolated restore; original root bindings retained. Do not activate here."
REASONS = {RECOVERY_MESSAGE: "backup", REHEARSAL_MESSAGE: "restore", FULL_RESTORE_MESSAGE: "restore"}
CLOSERS = {"backup": ("nightly", "recovery_admin"), "restore": ("restore",)}
PHASES = {"backup": ("closing", "established"), "restore": ("finished",)}
FIELDS = frozenset({"schema_version", "kind", "closed_by", "backup_id", "phase", "previous", "row", "refusal", "root", "parts",
                    "written_at"})
INCOMPLETE = "restore-incomplete.json"
UNFINISHED_COPY = ".incomplete-"     # the folder of a backup that is being made, or was cut off (``BackupStore.create``)
NEXT = "Start Qorqbot again."
# The package's launcher names itself here, so an answer can tell its owner the short command.
LAUNCHER = "QORQBOT_COMMAND"


def known_reason(row):
    """What a saved row means: ``open``, ``backup``, ``restore``, or ``None`` for a state or text this code does not know.
    No row reads as open. Everyone who has to tell these apart asks here, so there is one list."""
    if row is None or row["state"] == "open":
        return "open"
    return REASONS.get(row["message"]) if row["state"] == "closed" else None


class GateLocks:
    """The instance's lifetime lock and the installation's recovery lock, both held exclusively by this process."""

    def __init__(self, ownership, recovery):
        self.ownership, self.recovery = ownership, recovery

    def verify(self, paths):
        """Prove that these are the two locks of the installation at ``paths`` and that this process still holds them."""
        held = (self.ownership.identity, getattr(self.recovery, "identity", None))
        try:
            named = [os.stat(path, follow_symlinks=False) for path in
                     (InstanceOwnership(paths).path, LockPaths.under(paths.locks).recovery)]
        except OSError:
            named = []
        if None in held or held != tuple((info.st_dev, info.st_ino) for info in named):
            raise DomainError("ownership_lost", "These are not the two locks of this installation")


@contextmanager
def hold(paths):
    """Take both locks without waiting, the lifetime lock first, and give them back at the end."""
    ownership = InstanceOwnership(paths).acquire()
    try:
        with _with_recovery(paths, ownership) as held:
            yield held
    finally:
        ownership.release()


@contextmanager
def _with_recovery(paths, ownership):
    """Both locks, for a caller that already owns the instance."""
    path = LockPaths.under(paths.locks).recovery
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    recovery = file_locks.open_lock(path.parent, path.name)
    try:
        try:
            recovery.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            raise DomainError("recovery_in_progress", "A backup or a restore of this installation is running. "
                              "Wait until it has ended.", retryable=True) from None
        yield GateLocks(ownership, recovery)
    finally:
        recovery.close()


# -- the record ----------------------------------------------------------------------------------------------------------------

def _valid(record):
    if not isinstance(record, dict) or set(record) != FIELDS or record["schema_version"] != 1:
        return False
    kind, row, previous = record["kind"], record["row"], record["previous"]
    return (kind in PHASES and record["closed_by"] in CLOSERS[kind] and record["phase"] in PHASES[kind]
            and all(isinstance(record[name], str) and record[name] for name in ("root", "written_at"))
            and all(record[name] is None or isinstance(record[name], str) for name in ("backup_id", "refusal"))
            and isinstance(record["parts"], list) and all(isinstance(part, str) for part in record["parts"])
            and isinstance(row, dict) and set(row) == {"revision", "updated_at"} and type(row["revision"]) is int
            and row["revision"] >= 1 and isinstance(row["updated_at"], str)
            and (previous is None or isinstance(previous, dict) and set(previous) == {"state", "message"}
                 and previous["state"] == "open" and isinstance(previous["message"], str)))


def read_record(paths):
    """The saved record, ``None`` when there is none, or ``{}`` for a file that is there but cannot be trusted."""
    path = paths.runtime / RECORD
    if not os.path.lexists(path):
        return None
    try:
        record = json.loads(private_files.read_private_file(path, directory_check=False))
    except (PrivateFileError, OSError, ValueError):
        return {}
    return record if _valid(record) else {}


def write_record(paths, record):
    """Save the record in one step, on the disk before this returns. The caller holds the locks."""
    if not _valid(record):
        raise DomainError("invalid_configuration", "The maintenance record is incomplete")
    private_files.replace_entry(paths.runtime, RECORD, (json.dumps(record, sort_keys=True) + "\n").encode())
    private_files.sync_folder(paths.runtime)


def remove_record(paths):
    private_files.remove_entry(paths.runtime, RECORD, missing_ok=True)
    private_files.sync_folder(paths.runtime)


def _drop_record(paths):
    """Remove the record of a row that is open and saved. It fits no row any more, so one that stays does no harm and the next
    start tries again."""
    try:
        remove_record(paths)
    except (OSError, PrivateFileError) as error:
        LOGGER.warning("The record of an ended closure could not be removed: %r", error)


def fits(record, row):
    """Whether ``record`` was written for exactly this closed row. Revision and time must both be the row's: a row that was
    deleted and inserted again starts at revision 1 again."""
    return bool(record and row is not None and row["state"] == "closed" and known_reason(row) == record["kind"]
                and record["row"] == {name: row[name] for name in ("revision", "updated_at")})


def _left_over(record, row):
    """Whether ``record`` was written for an earlier closing than the one of this closed row, so that it says nothing about it.
    A version that keeps no record can close after one that was killed before it removed its own. The revision decides: while
    the row exists it only grows. It is the same when the row was deleted and made again, or when the recorded closing was never
    saved. Then only the times are left, and a row that is not clearly older than the record counts as later: the owner is
    asked (``gate_record_missing``), and nothing opens by itself."""
    if not record or fits(record, row) or row["state"] != "closed":
        return False
    then = record["row"]
    if row["revision"] != then["revision"]:
        return row["revision"] > then["revision"]
    return row["updated_at"] >= then["updated_at"]


def record_of(paths, row):
    """The saved record as ``read_record`` gives it, or ``None`` when it is left over from an earlier closing."""
    record = read_record(paths)
    return None if record and record["root"] == str(paths.operations) and row is not None and _left_over(record, row) else record


# -- an unfinished restore -----------------------------------------------------------------------------------------------------

def unfinished_restore(paths):
    """The first sign of a restore that did not reach its end, or ``None``. The Context restore's journal stays after a good
    restore with the phase ``complete``; any other phase, a link or a file that cannot be read counts as unfinished."""
    for path in sorted(paths.runtime.glob(INCOMPLETE + "*")):
        if path.name == INCOMPLETE or path.name.startswith(INCOMPLETE + ".held-"):
            return path.name
    journal = paths.context.parent / f".{paths.context.name}.context-restore.json"
    if not os.path.lexists(journal):
        return None
    try:
        if journal.is_symlink() or json.loads(journal.read_bytes())["phase"] != "complete":
            return journal.name
    except (OSError, ValueError, KeyError, TypeError):
        return journal.name
    return None


def _refuse_unfinished(paths):
    if sign := unfinished_restore(paths):
        raise DomainError("restore_unfinished", "A restore of this installation did not finish. Run the restore again.",
                          details={"sign": sign})


def record_finished_restore(paths, *, backup_id, original_root, parts, locks=None):
    """Say that a restore is complete: every part is in place and checked. It writes the record and opens nothing.

    Only at the original place, and only over a row that a restore closed. ``locks`` is the caller's own ``GateLocks`` when it
    already holds both; without it they are taken here."""
    if locks is None:
        with hold(paths) as locks:
            return record_finished_restore(paths, backup_id=backup_id, original_root=original_root, parts=parts, locks=locks)
    if type(locks) is not GateLocks:
        raise DomainError("invalid_configuration", "A finished restore is recorded only under the installation's two locks")
    locks.verify(paths)
    if str(UUID(str(backup_id))) != backup_id:
        raise DomainError("validation_error", "A finished restore names its backup by a canonical UUID")
    if str(original_root) != str(paths.operations):
        raise DomainError("restore_other_root", "This backup belongs to another folder. A copy in this folder stays closed.",
                          details={"original": str(original_root)})
    _refuse_unfinished(paths)
    row = _saved_row(paths.database)
    if known_reason(row) != "restore":
        raise DomainError("gate_record_mismatch", "Writes of this installation were not closed by a restore")
    record = {"schema_version": 1, "kind": "restore", "closed_by": "restore", "backup_id": backup_id, "phase": "finished",
              "previous": None, "row": {"revision": row["revision"], "updated_at": row["updated_at"]}, "refusal": None,
              "root": str(paths.operations), "parts": [str(part) for part in parts], "written_at": utc_now()}
    write_record(paths, record)
    return record


def _read_one(database, query):
    """One row of the saved store, read without changing anything."""
    return _read(database, query, lambda cursor: cursor.fetchone())


def _read(database, query, take):
    """``take`` of the query's cursor; the store is opened for reading only."""
    try:
        with closing(sqlite3.connect(Path(database).resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            return take(connection.execute(query))
    except (OSError, sqlite3.Error) as error:
        raise DomainError("invalid_database", "The operational database cannot be read") from error


def _saved_row(database):
    row = _read_one(database, "SELECT * FROM maintenance_state WHERE id='service'")
    return dict(row) if row else None


COUNT_CLAIMS = "SELECT COUNT(*) FROM resource_claims"


def _claims(database):
    return _read_one(database, COUNT_CLAIMS)[0]


def _refuse_claims(claims):
    """For a restore only: the changes that a start finishes after a cut-off backup have no place in a restored copy."""
    if claims:
        raise DomainError("effects_in_progress", "The restored data holds unfinished file changes, which a good backup never "
                          "does. Restore the backup again.", details={"claims": claims})


# -- opening -------------------------------------------------------------------------------------------------------------------

def judge(paths, row, *, not_from_a_backup=False):
    """The record that allows this closed row to be opened (``None`` for a backup window of a version that wrote none), or the
    refusal. It reads only."""
    _refuse_unfinished(paths)
    reason, record = known_reason(row), record_of(paths, row)
    if reason is None:
        raise DomainError("maintenance_reason_unknown", "Writes are closed for a reason that this version does not know. "
                          "Nothing was changed.", details={"state": row["state"], "message": row["message"]})
    if reason == "restore" and (not record or record["kind"] != "restore"):
        raise DomainError("restore_rehearsal", "This is a restored copy that was not recorded as finished. It stays closed.")
    if not record:          # none, or one that cannot be read and so says nothing
        if not not_from_a_backup:
            raise DomainError(
                "gate_record_missing", "This installation has no record of why it is closed. It was probably closed by a backup of "
                "an older version. Qorqbot cannot see whether its database file was copied here out of a backup. If it was, do not "
                "open it: restore the backup instead. If it was not, run the command again with --database-not-from-a-backup.")
        return None
    if record["kind"] == "restore" and record["root"] != str(paths.operations):
        raise DomainError("restore_other_root", "This restore belongs to another folder. A copy in this folder stays closed.",
                          details={"original": record["root"]})
    if not fits(record, row) or record["root"] != str(paths.operations):
        raise DomainError("gate_record_mismatch", "The database file is not the one that Qorqbot closed. It was replaced by hand. "
                          'Restore a backup. The steps are in the guide, under "If Qorqbot does not start".')
    return record


def open_gate(paths, database, locks, *, not_from_a_backup=False):
    """Open the gate of a stopped installation, or refuse with nothing changed. ``database`` is its validated store."""
    if type(locks) is not GateLocks:
        raise DomainError("invalid_configuration", "The gate is opened only under the installation's two locks")
    locks.verify(paths)
    with database.transaction(operation="maintenance.open") as uow:
        repository = uow.repository("maintenance_state")
        row = repository.get("service")
        if known_reason(row) == "open":
            return {"state": "already_open", "next": NEXT}
        record = judge(paths, row, not_from_a_backup=not_from_a_backup)
        claims = uow.connection.execute(COUNT_CLAIMS).fetchone()[0]
        kind = known_reason(row)
        if kind == "restore":
            _refuse_claims(claims)
        # Exactly as it was before the window; a closure whose earlier state is not known ends as plainly open.
        previous = record["previous"] if record and kind == "backup" else {"state": "open", "message": ""}
        if previous is None:
            repository.delete("service", expected_revision=row["revision"])
        else:
            repository.update("service", dict(previous), expected_revision=row["revision"])
        if record and kind == "backup":     # the owner is told of each one (``backup_notices``)
            backup_notices.remember_cut_off(uow, paths, record, version=database.assembly.target.version)
    _drop_record(paths)         # the row is open and saved, so nothing after it makes this a refusal
    return {"state": "opened", "kind": kind, "closed_by": record["closed_by"] if record else None,
            "backup_id": record["backup_id"] if record else None, "phase": record["phase"] if record else None,
            "unfinished_changes": claims, "next": NEXT}


class RecordedGate(DatabaseMaintenanceGate):
    """The barrier's gate, which also keeps the record. Closing writes the record first and then the row; opening does the
    opposite. So a process that ends between two steps leaves an open row with a record that fits nothing, or a closed row with
    a record that fits it. ``window`` says who closes next and for which backup."""

    def __init__(self, database, paths):
        super().__init__(database)
        self.paths, self.window, self._record = paths, ("recovery_admin", None), None

    def closing(self, closure):
        """The record, on the disk before the closed row is saved. The base does not ask for one when something else closed it."""
        closed_by, backup_id = self.window
        previous = closure.previous
        record = {"schema_version": 1, "kind": "backup", "closed_by": closed_by, "backup_id": backup_id, "phase": "closing",
                  "previous": {"state": "open", "message": previous["message"]} if previous else None,
                  "row": {"revision": closure.revision, "updated_at": closure.updated_at}, "refusal": None,
                  "root": str(self.paths.operations), "parts": [], "written_at": utc_now()}
        write_record(self.paths, record)
        self._record = record

    def established(self, closure):
        """On the disk before the first byte is copied."""
        if closure.revision is not None:
            self._record = {**self._record, "phase": "established"}
            write_record(self.paths, self._record)

    def restore(self, closure):
        super().restore(closure)
        if closure.revision is not None:
            self._record = None
            _drop_record(self.paths)


def _remove_unfinished_copies(paths):
    """Remove what cut-off backups left in this installation's own backup folder: real folders named ``.incomplete-*`` directly
    in it. Only for a caller that holds both locks, so no backup is being made there. No link is followed, and no other place is
    looked at: another installation or program may use it. What cannot be removed is logged and stays."""
    place = paths.runtime / "backups"
    if not os.path.lexists(place):
        return
    try:
        if any(path.is_symlink() for path in (place, *place.parents)):
            raise OSError("the path crosses a symbolic link")
        with closing(private_files.open_folder(place)) as folder:
            for name in sorted(private_files.list_entries(folder)):
                if not name.startswith(UNFINISHED_COPY):
                    continue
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
    """What a start does before it checks the store, once it owns the instance: undo the closure of a backup window that its
    process did not live to end. Only with a record that fits, written by a backup of this very folder, through the same checks
    as the command. The opened record, or ``None`` when there was nothing of the kind: a closure without such a record stays, and
    the start is refused for it as before. A record that an open row no longer needs is removed."""
    row = _saved_row(database.path)
    reason, record = known_reason(row), read_record(paths)
    if reason == "open":
        if record is not None:
            _drop_record(paths)
        return None
    record = record_of(paths, row)
    if reason != "backup" or not record or record["kind"] != "backup":
        return None
    database.open_existing()
    with _with_recovery(paths, ownership) as held:
        open_gate(paths, database, held)
        _remove_unfinished_copies(paths)                            # after the state is saved: a start works whatever happens here
    LOGGER.warning("The last backup was cut off; its closure of writes was undone (%s, %s, %s)", record["closed_by"],
                   record["backup_id"] or "no backup chosen yet", record["phase"])
    return record


def _refusal(paths, row):
    """Why ``open`` would refuse this closed row, or ``None``; as ``open_gate`` decides it, but reading only."""
    try:
        judge(paths, row)
        if known_reason(row) == "restore":
            _refuse_claims(_claims(paths.database))
    except DomainError as error:
        return error
    return None


def _backups(database):
    """The rows behind the owner's cards. What the owner closed there is not said here again."""
    return _read(database, backup_notices.ROWS, lambda cursor: [dict(row) for row in cursor.fetchall()])


def describe(paths):
    """What ``status`` prints: the saved state, what is known about it, whether ``open`` would be refused, what the owner does
    next, the owner's cards about backups (``notices``) and what there is to say of their place. It reads only and takes no
    lock, so a running Qorqbot may change it a moment later."""
    row = _saved_row(paths.database)
    reason, record = known_reason(row), record_of(paths, row)
    result = {"state": row["state"] if row else "open", "reason": reason}
    if told := [notice["text"] for notice in backup_notices.stored(_backups(paths.database))]:
        result["notices"] = told
    if place := backup_place.told(paths):
        result["backup_place"] = place
    if reason == "open":
        return result
    if record:
        result.update({name: record[name] for name in ("closed_by", "backup_id", "phase", "refusal", "written_at")})
    if refused := _refusal(paths, row):
        result["refused"] = {"code": refused.code, "message": refused.message}
    return {**result, "advice": advice(paths)}


def open_command(paths):
    """The command that opens this installation, for its owner to copy."""
    if launcher := os.environ.get(LAUNCHER):
        return launcher + " reopen"
    return shlex.join([sys.executable, "-B", "-m", "qorqut.storage.maintenance_gate", "--instance-root", str(paths.instance_root),
                       "open"])


def advice(paths):
    """Why a stopped installation is closed and what its owner does next, or ``None`` when it is open. The command is named only
    where it can help; a missing record is such a case, because the command then says what has to be answered first."""
    row = _saved_row(paths.database)
    reason = known_reason(row)
    if reason == "open":
        return None
    refused = _refusal(paths, row)
    if refused is None and reason == "backup":
        return ("A backup is running, or the last one was cut off. Your data was not changed. If Qorqbot is stopped, its next "
                "start ends this by itself.")
    if refused is not None and refused.code != "gate_record_missing":
        return "Qorqbot is closed and cannot be opened as it is. " + refused.message
    why = ("The restore is complete. Qorqbot stays closed until you open it." if reason == "restore" else
           "Qorqbot is closed, probably by a backup of an older version that did not finish.")
    return f"{why} Make sure that Qorqbot is stopped, then run:\n{open_command(paths)}\nAfter that, start Qorqbot again."


def _store(paths, extensions_config):
    """The installation's store, checked against this version exactly as a start checks it."""
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import installed_selection
    from qorqut.bootstrap.legacy_selection import effective_selection
    from qorqut.service.changes import ChangeFeed
    # An entry that the next start carries over is left out, as the start does.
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
    if options.command == "status" and options.database_not_from_a_backup:
        parser.error("--database-not-from-a-backup belongs to open only")
    try:
        paths = instance_paths_from_arguments(options, required=())
        if options.command == "status":
            result = describe(paths)
        else:
            with hold(paths) as locks:
                database = _store(paths, options.extensions_config)
                try:
                    result = open_gate(paths, database, locks, not_from_a_backup=options.database_not_from_a_backup)
                finally:
                    database.close()
        response, status = {"ok": True, "result": result}, 0
    except DomainError as error:
        response, status = {"ok": False, "error": error.to_dict()}, 1
    except (OSError, ValueError, sqlite3.Error) as error:
        response, status = {"ok": False, "error": {"code": "invalid_request", "message": str(error)}}, 1
    sys.stdout.write(json.dumps(response) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
