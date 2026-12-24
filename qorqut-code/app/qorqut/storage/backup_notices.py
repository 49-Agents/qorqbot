"""What the owner is told about backups: one that failed or was refused, one that was cut off, and changes that stay paused.

The facts are rows of ``backup_runs`` (``BackupStore._remember`` writes the finished and the failed ones). This module adds a
backup that was refused before it began, with the state ``failed`` that earlier versions know, and one that was cut off, as a
row of its own: its backup may be taken up again and end well, and the owner is still told. Nothing else reads the table, and
neither kind counts as a backup.

A complete backup has the state ``complete`` and says itself, in its manifest, that it is complete (``complete`` is true, also
when parts are left out on purpose and named there). The manifest of an earlier version does not say so, because its backups left
parts out. A pause is not stored: it lives in the process that refuses the writes. A backup whose row a full disk does not take is
told from the memory of the process (``_held``), under the id its row gets, so that the owner sees one card for it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.storage.database import could_not_write

CUT_OFF = "backup_cut_off"
CANCELLED = "cancelled"                 # the owner stopped the job; nothing to tell
SESSION_OPEN = "agent_sessions_open"
SESSION_OPENING = "sessions_opening"
NO_RECEIPT = "backup_receipt_unwritable"
UNWRITABLE = "Qorqbot could not write to its database. The disk may be full. Free some space."
READ = 1000                             # the newest rows; a backup a day fills them in years
# Newest first by the time they were asked for, which nothing changes later; closing a card changes ``updated_at``.
ROWS = ("SELECT id, state, manifest_json, error_json, created_at, updated_at FROM backup_runs "
        f"ORDER BY created_at DESC, id LIMIT {READ}")
# Names an owner knows a core service by. An extension's service has the extension's name; any other keeps its own.
PARTS = {"native_chat": "Chat", "signoffs": "Signoffs", "expert_agents": "Experts", "broadcast_dispatcher": "Broadcasts",
         "write admission": "a change that was still being saved"}
REASONS = {"timeout": "It took too long.",
           "session_inventory_unavailable": "Qorqbot could not check whether an agent session was open.",
           "configuration_changed": "The backup settings were changed while it waited.",
           "recovery_not_quiescent": "Qorqbot could not pause its own work.",
           "database_replaced": "The database file was replaced while Qorqbot was running.",
           NO_RECEIPT: "Qorqbot could not write to its own folder. The disk may be full."}
# Not "put the earlier file back": by hand, the -wal and -shm files of one database can end up beside another.
GUIDE = 'The steps are in the guide, under "If Qorqbot does not start".'


def _insert(uow, identity, *, path, version, error, asked, ended):
    uow.repository("backup_runs").insert({"id": identity, "path": str(path), "state": "failed", "schema_version": version,
                                          "checksum": None, "manifest_json": {}, "error_json": error, "created_at": asked,
                                          "updated_at": ended})


def _text(seconds):
    return local_time.utc_text(datetime.fromtimestamp(seconds, timezone.utc))


def remember_cut_off(uow, paths, record, *, version):
    """In the transaction that undoes the closure of a cut-off backup, so that neither is there without the other. A backup
    that is recorded as complete by now ended well before Qorqbot did, and is not called cut off."""
    identity, now = record["backup_id"], utc_now()
    row = uow.repository("backup_runs").get(identity) if identity else None
    if row is not None and made_at(row):
        return
    _insert(uow, new_id(), path=paths.runtime / "backups" / (identity or ""), version=version, asked=now, ended=now,
            error=DomainError(CUT_OFF, "Qorqbot ended while this backup was running",
                              details={"backup_id": identity, "closed_by": record["closed_by"]}).to_dict())


def remember_refused(database, path, generation, capture):
    """A nightly backup that ended before anything was copied: its receipt says so, and its row is missing until this."""
    if (capture.get("error") or {}).get("code") == CANCELLED:
        return
    with database.transaction(operation="backup.remember") as uow:
        if uow.repository("backup_runs").get(generation) is None:
            _remember(uow, path, database.assembly.target.version, generation, capture)


def _remember(uow, path, version, generation, capture):
    asked = capture["request"]["requested_at"]
    _insert(uow, generation, path=path, version=version, error=capture.get("error") or {}, asked=_text(asked),
            ended=_text(capture.get("ended_at", asked)))


# -- what the card says --------------------------------------------------------------------------------------------------------

def part_name(runtime, name):
    """The name the owner knows this part of Qorqbot by, from the dashboard; else its own."""
    for extension in runtime.selection.extensions:
        if any(item.name == name for item in _services(runtime, extension)):
            found = runtime.extension_registry.get(extension.id) if runtime.extension_registry is not None else None
            return getattr(found, "name", None) or extension.id
    return PARTS.get(name, name)


def _services(runtime, extension):
    gates = runtime.extension_gates or {}
    return tuple(gate.declaration() for gate in gates[extension.id]) if extension.id in gates else extension.services()


def _day(value):
    here = local_time.local(value)
    return f"{here.day} {here.strftime('%B')}" + (f" {here.year}" if here.year != local_time.local(utc_now()).year else "")


def _object(value):
    value = json.loads(value) if isinstance(value, str) else value
    return value if isinstance(value, dict) else {}


def _error(row):
    return _object(row["error_json"])


def made_at(row):
    """When this complete backup was made, or ``None`` for anything else. The manifest has the time of the backup itself: the
    row keeps the time of its first try, and is written again when the backup is checked again."""
    manifest = _object(row["manifest_json"])
    return (manifest.get("created_at") or row["created_at"]) if row["state"] == "complete" and manifest.get("complete") is True else None


def rows(database):
    with database.read() as uow:
        return [dict(row) for row in uow.connection.execute(ROWS)]


def _reason(error, details):
    """Why, as a sentence the owner can read, or nothing. The error's own message is never shown: it can hold a path. A backup
    that has something to say to the owner puts it in ``details.owner_message``, and the part that failed in ``details.parts``."""
    parts = [part for part in details.get("parts") or () if isinstance(part, str) and part]
    if parts:
        return f" {'This part' if len(parts) == 1 else 'These parts'} could not be saved: {', '.join(parts)}."
    told = details.get("owner_message")
    reason = told.strip() if isinstance(told, str) else REASONS.get(error.get("code"))
    return f" {reason}" if reason else ""


def _failure(failed, last, name):
    error = _error(failed)
    details = error.get("details") or {}
    day = _day(failed["created_at"])
    if error.get("code") == SESSION_OPEN or details.get("open_session"):
        text = (f"The backup of {day} did not start, because an agent session was open. "
                "Close open sessions before the backup, or choose another time.")
    elif error.get("code") == SESSION_OPENING:
        text = (f"The backup of {day} did not start, because an agent session was still being opened. "
                "Choose another time, or restart Qorqbot if this happens again.")
    elif details.get("part") and error.get("code") != "backup_incomplete":
        # An incomplete backup names its part in here too, by an internal name; what it has for the owner is in ``_reason``.
        text = f"The backup of {day} did not finish. A part of Qorqbot ({name(details['part'])}) did not stop in time."
    else:
        # Without a receipt nothing was begun.
        text = f"The backup of {day} did not {'start' if error.get('code') == NO_RECEIPT else 'finish'}.{_reason(error, details)}"
    so_far = f"The last complete backup is from {_day(last)}." if last else "There is no complete backup yet."
    return {"id": failed["id"], "kind": "failed", "text": f"{text} {so_far}"}


def stored(found, name=lambda part: part):
    """The notices that the rows (newest first) give. A closed one is left out; it stays in the table."""
    notices = []
    good = [at for at in map(made_at, found) if at]
    last = max(good, default=None)
    failures = [row for row in found if row["state"] == "failed" and _error(row).get("code") != CUT_OFF]
    # A backup that has its own failure is told once, by that one. It can have both: the backup ended, but its closure of writes
    # could not be undone until the next start.
    told = {row["id"] for row in failures}
    cut = [row for row in found if row["state"] == "failed" and _error(row).get("code") == CUT_OFF
           and (_error(row).get("details") or {}).get("backup_id") not in told]
    if cut and not _error(cut[0]).get("closed"):
        # How many in a row: a complete backup between two of them ends the row, a failed or refused one does not.
        before = max((at for at in good if at < cut[0]["created_at"]), default="")
        count = sum(row["created_at"] > before for row in cut)
        later = last is not None and last > cut[0]["created_at"]
        which = "A backup was" if count == 1 else f"{count} backups were"
        if not later:
            which = "The last backup was" if count == 1 else f"The last {count} backups were"
        notices.append({"id": cut[0]["id"], "kind": "cut_off", "text": (
            f"{which} cut off because Qorqbot ended while {'it was' if count == 1 else 'they were'} running. Your data was not changed."
            + (f" The last complete backup is from {_day(last)}." if later else ""))})
    failed = next((row for row in failures if _error(row).get("code") != CANCELLED), None)
    # ``updated_at`` of a failure is its end; only closing its card changes that, and a closed one is not shown.
    if failed and not _error(failed).get("closed") and (last is None or last < failed["updated_at"]):
        notices.append(_failure(failed, last, name))
    return notices


def pause(quiescer, name=lambda part: part):
    """Why this process refuses writes outside a backup window: ``(reason, part)``, or ``None``."""
    reason, part = quiescer.paused, quiescer.paused_by
    return None if reason is None else (reason, None if part is None else name(part))


def refusal(runtime):
    """``{"reason": ..., "part": ...}`` for a refused change; both are ``None`` while a backup or a start is at work."""
    quiescer = getattr(runtime, "recovery_quiescer", None)
    reason, part = (None if quiescer is None else pause(quiescer, lambda part: part_name(runtime, part))) or (None, None)
    return {"reason": reason, "part": part}


def paused(quiescer, found, paths, name=lambda part: part, reading=lambda: False):
    """The notice of a pause. It belongs to the running process and goes with it, so it has no row and cannot be closed for good.
    It names a next step that works: see ``_after_replacement`` for the one state in which a restart alone may not. ``reading``
    says whether the dashboard still shows the owner's data, asked only after a replacement."""
    why = pause(quiescer, name)
    if why is None:
        return []
    reason, part = why
    if reason == "waiting":
        text = (f"A backup could not start because a part of Qorqbot ({part}) did not stop in time. Changes are paused until it "
                "does. If this is still shown after a few minutes, restart Qorqbot.")
    elif reason == "not_started":
        closed_by, identity = quiescer.maintenance_gate.window
        finished = next((row["state"] == "complete" for row in found if row["id"] == identity), False)
        text = (f"The backup is finished, but a part of Qorqbot ({part}) did not start again." if finished else
                f"A part of Qorqbot ({part}) did not start again after a backup."
                # Only the nightly backup is known to have no row because it did not finish.
                + (" That backup did not finish." if closed_by == "nightly" else "")) + " Changes are paused. Restart Qorqbot."
    elif reason == "replaced":
        text = _after_replacement(paths, reading())
    else:
        text = "Changes have been paused since the last backup. " + (
            f"{UNWRITABLE} Changes open again by themselves." if reason == "unwritable" else "Restart Qorqbot.")
    return [{"id": f"paused:{reason}:{quiescer.paused_by or ''}", "kind": "paused", "text": text}]


def _after_replacement(paths, reading):
    """The database file was replaced by hand. A start serves the new file when it is open, and what this process has changed is
    not in it. One that came out of a backup is closed, and neither a start nor ``reopen`` opens it. Noticed at the beginning of
    a backup, the served file can still be read (``reading``); noticed during one, it stays closed."""
    from . import maintenance_gate
    try:
        closed = maintenance_gate.advice(paths)
    except DomainError:
        closed = True
    what = (("Changes are paused, and no backup was made. " if reading else "Changes have been paused since the last backup. ")
            + "The database file was replaced while Qorqbot was running. ")
    copy = "Copy what you need from the dashboard first. " if reading else ""
    if closed:
        return what + copy + "Stop Qorqbot. Then restore a backup. " + GUIDE
    return (what + "After a restart Qorqbot uses the new file, and your latest changes are not in it. " + copy
            + ("Then restart Qorqbot." if reading else "Restart Qorqbot."))


def _reading(database):
    """Whether the served store can be read and its saved gate lets the dashboard read it."""
    try:
        with database.read() as uow:
            row = uow.repository("maintenance_state").get("service")
    except DomainError:
        return False
    return row is None or row["state"] == "open"


def _held(runtime):
    """The captures without a row that the running process keeps (``MaintenanceCaptureService.held``)."""
    capture = getattr(runtime, "maintenance_capture", None)
    return {} if capture is None else capture.held()


def _with_held(found, held):
    """The rows, and what is held as the rows it will be. A row that is there already says how that backup ended."""
    there = {row["id"] for row in found}
    extra = [{"id": identity, "state": "failed", "manifest_json": {}, "error_json": capture.get("error") or {},
              "created_at": _text(capture["request"]["requested_at"]),
              "updated_at": _text(capture.get("ended_at", capture["request"]["requested_at"]))}
             for identity, capture in held.items() if identity not in there]
    return sorted((*found, *extra), key=lambda row: row["created_at"], reverse=True) if extra else found


def readable(runtime):
    """Whether the cards may be read although the saved gate is closed: only while this process itself has paused changes after a
    backup. Any other closure keeps refusing every request."""
    return refusal(runtime)["reason"] is not None


def view(runtime):
    """``{"notices": [...]}`` for the owner's dashboard, the most urgent first."""
    def name(part):
        return part_name(runtime, part)
    held = _held(runtime)                       # before the rows: one that is written in between is then in both, not in neither
    found = _with_held(rows(runtime.database), held)
    pause_now = paused(runtime.recovery_quiescer, found, runtime.paths, name, lambda: _reading(runtime.database))
    return {"notices": pause_now + stored(found, name)}


def close(runtime, identity):
    """The owner closed one card. It stays closed in every browser; a new failure is a new card. While the disk takes no write
    the card stays, and the owner reads the same reason as on it."""
    try:
        with runtime.application.writer_admission.writer(), runtime.database.transaction(operation="backup.notice") as uow:
            repository = uow.repository("backup_runs")
            row = repository.get(identity)
            if row is None and (capture := _held(runtime).get(identity)) is not None:
                _remember(uow, runtime.maintenance_capture.maintenance.backups.destination / identity,
                          runtime.database.assembly.target.version, identity, capture)
                row = repository.get(identity)
            if row is None or row["state"] != "failed":
                raise DomainError("not_found", "This notice is gone")
            if not _error(row).get("closed"):
                repository.update(identity, {"error_json": {**_error(row), "closed": True}}, expected_revision=row["revision"])
    except DomainError as error:
        if could_not_write(error):
            raise DomainError("storage_full", UNWRITABLE) from error
        raise
    return view(runtime)
