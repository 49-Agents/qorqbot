"""Rows of ``backup_runs`` are the facts. A pause has no row, nor has what a full disk does not take (``held``)."""
from datetime import datetime, timezone
import json

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.storage.database import could_not_write

CUT_OFF = "backup_cut_off"
NO_RECEIPT = "backup_receipt_unwritable"
GUIDE = 'The steps are in the guide, under "If Qorqbot does not start".'
UNWRITABLE = "Qorqbot could not write to its database. The disk may be full. Free some space."
# Ordered by the time asked for: closing a card changes ``updated_at``.
ROWS = ("SELECT id, state, manifest_json, error_json, created_at, updated_at FROM backup_runs "
        "ORDER BY created_at DESC, id LIMIT 1000")
PARTS = {"native_chat": "Chat", "signoffs": "Signoffs", "expert_agents": "Experts", "broadcast_dispatcher": "Broadcasts",
          "write admission": "a change that was still being saved"}
REASONS = {"timeout": "It took too long.",
           "session_inventory_unavailable": "Qorqbot could not check whether an agent session was open.",
           "configuration_changed": "The backup settings were changed while it waited.",
           "recovery_not_quiescent": "Qorqbot could not pause its own work.",
           "database_replaced": "The database file was replaced while Qorqbot was running.",
           NO_RECEIPT: "Qorqbot could not write to its own folder. The disk may be full."}


def _insert(uow, identity, *, path, version, error, asked, ended):
    uow.repository("backup_runs").insert({
        "id": identity, "path": str(path), "state": "failed", "schema_version": version, "checksum": None, "manifest_json": {},
        "error_json": error, "created_at": asked, "updated_at": ended})


def remember_cut_off(uow, paths, record, *, version):
    """``uow`` is the transaction that undoes the closure; ``record`` is the gate's."""
    identity, now = record["backup_id"], utc_now()
    row = uow.repository("backup_runs").get(identity) if identity else None
    if row is None or not made_at(row):
        error = DomainError(CUT_OFF, "Qorqbot ended while this backup was running",
                            details={"backup_id": identity, "closed_by": record["closed_by"]})
        _insert(uow, new_id(), path=paths.runtime / "backups" / (identity or ""), version=version, error=error.to_dict(),
                asked=now, ended=now)


def _capture_row(identity, capture):
    """``capture`` is a receipt's failed one; its times are epoch seconds."""
    asked = capture["request"]["requested_at"]
    created, updated = (local_time.utc_text(datetime.fromtimestamp(at, timezone.utc))
                        for at in (asked, capture.get("ended_at", asked)))
    return {"id": identity, "state": "failed", "manifest_json": {}, "error_json": capture.get("error") or {},
            "created_at": created, "updated_at": updated}


def _insert_capture(uow, database, path, identity, capture):
    row = _capture_row(identity, capture)
    _insert(uow, identity, path=path, version=database.assembly.target.version, error=row["error_json"],
            asked=row["created_at"], ended=row["updated_at"])


def remember_refused(database, path, generation, capture):
    if (capture.get("error") or {}).get("code") != "cancelled":
        with database.transaction(operation="backup.remember") as uow:
            if uow.repository("backup_runs").get(generation) is None:
                _insert_capture(uow, database, path, generation, capture)


def part_name(runtime, name):
    for extension in runtime.selection.extensions:
        gates = runtime.extension_gates or {}
        services = ([gate.declaration() for gate in gates[extension.id]] if extension.id in gates else extension.services())
        if any(service.name == name for service in services):
            registry = runtime.extension_registry
            return getattr(registry and registry.get(extension.id), "name", None) or extension.id
    return PARTS.get(name, name)


def _day(value):
    day = local_time.local(value)
    year = "" if day.year == local_time.local(utc_now()).year else f" {day.year}"
    return f"{day.day} {day.strftime('%B')}{year}"


def _object(value):
    value = json.loads(value) if isinstance(value, str) else value
    return value if isinstance(value, dict) else {}


def _error(row):
    return _object(row["error_json"])


def made_at(row):
    """``None`` for any row but a complete backup's, also of a version that left parts out."""
    manifest = _object(row["manifest_json"])
    if row["state"] == "complete" and manifest.get("complete") is True:
        return manifest.get("created_at") or row["created_at"]


def rows(database):
    with database.read() as uow:
        return [dict(row) for row in uow.connection.execute(ROWS)]


def _reason(error, details):
    """"" or a sentence after a space. The error's own message can hold a path and is never shown."""
    parts = [part for part in details.get("parts") or () if isinstance(part, str) and part]
    if parts:
        return f" {'These parts' if len(parts) > 1 else 'This part'} could not be saved: {', '.join(parts)}."
    told = details.get("owner_message")
    told = told.strip() if isinstance(told, str) else REASONS.get(error.get("code"))
    return " " + told if told else ""


def _last_backup(at):
    return f"The last complete backup is from {_day(at)}."


def _failed_card(row, last, name):
    error = _error(row)
    code, details = error.get("code"), error.get("details") or {}
    if code == "agent_sessions_open" or details.get("open_session"):
        what = ("start, because an agent session was open. Close open sessions before the backup, or choose another time.")
    elif code == "sessions_opening":
        what = ("start, because an agent session was still being opened. Choose another time, or restart Qorqbot if this "
                "happens again.")
    elif details.get("part") and code != "backup_incomplete":  # that code names its part by an internal name
        what = f"finish. A part of Qorqbot ({name(details['part'])}) did not stop in time."
    else:
        what = ("start." if code == NO_RECEIPT else "finish.") + _reason(error, details)
    so_far = _last_backup(last) if last else "There is no complete backup yet."
    return {"id": row["id"], "kind": "failed", "text": f"The backup of {_day(row['created_at'])} did not {what} {so_far}"}


def _cut_off_card(cut, good, last):
    newest = cut[0]["created_at"]
    # A complete backup ends the count; a failed or refused one does not.
    since = max((at for at in good if at < newest), default="")
    count = sum(row["created_at"] > since for row in cut)
    later = last is not None and last > newest
    which = "backup was" if count == 1 else f"{count} backups were"
    which = "The last " + which if not later else "A " + which if count == 1 else which
    text = (f"{which} cut off because Qorqbot ended while {'it was' if count == 1 else 'they were'} running. "
            "Your data was not changed.")
    return {"id": cut[0]["id"], "kind": "cut_off", "text": f"{text} {_last_backup(last)}" if later else text}


def stored(found, name=lambda part: part):
    """``found`` are the rows, newest first."""
    good = [at for at in map(made_at, found) if at]
    last = max(good, default=None)
    failed, cut = [], []
    for row in found:
        if row["state"] == "failed":
            (cut if _error(row).get("code") == CUT_OFF else failed).append(row)
    # A backup with a failure of its own is told by that one only.
    told = {row["id"] for row in failed}
    cut = [row for row in cut if (_error(row).get("details") or {}).get("backup_id") not in told]
    cards = [_cut_off_card(cut, good, last)] if cut and not _error(cut[0]).get("closed") else []
    newest = next((row for row in failed if _error(row).get("code") != "cancelled"), None)
    if newest and not _error(newest).get("closed") and (last is None or last < newest["updated_at"]):
        cards.append(_failed_card(newest, last, name))
    return cards


def refusal(runtime):
    """Both are ``None`` while a backup or a start is at work."""
    quiescer = getattr(runtime, "recovery_quiescer", None)
    reason = None if quiescer is None else quiescer.paused
    part = None if reason is None else quiescer.paused_by
    return {"reason": reason, "part": None if part is None else part_name(runtime, part)}


def readable(runtime):
    """Whether the cards may be read although the saved gate is closed."""
    return refusal(runtime)["reason"] is not None


def _reading(database):
    try:
        with database.read() as uow:
            row = uow.repository("maintenance_state").get("service")
    except DomainError:
        return False
    return row is None or row["state"] == "open"


def _replaced(runtime):
    from . import maintenance_gate
    reading = _reading(runtime.database)
    try:
        closed = maintenance_gate.advice(runtime.paths)
    except DomainError:
        closed = True
    copy = "Copy what you need from the dashboard first. " if reading else ""
    return (("Changes are paused, and no backup was made. " if reading else "Changes have been paused since the last backup. ")
            + "The database file was replaced while Qorqbot was running. "
            + (f"{copy}Stop Qorqbot. Then restore a backup. {GUIDE}" if closed else
               "After a restart Qorqbot uses the new file, and your latest changes are not in it. "
               f"{copy}{'Then restart' if reading else 'Restart'} Qorqbot."))


def _paused_cards(runtime, found):
    quiescer, (reason, part) = runtime.recovery_quiescer, refusal(runtime).values()
    if reason is None:
        return []
    if reason == "waiting":
        text = (f"A backup could not start because a part of Qorqbot ({part}) did not stop in time. Changes are paused until it "
                "does. If this is still shown after a few minutes, restart Qorqbot.")
    elif reason == "not_started":
        closed_by, identity = quiescer.maintenance_gate.window
        if next((row["state"] for row in found if row["id"] == identity), None) == "complete":
            text = f"The backup is finished, but a part of Qorqbot ({part}) did not start again."
        else:
            text = f"A part of Qorqbot ({part}) did not start again after a backup."
            if closed_by == "nightly":  # of another kind of backup it is not known
                text += " That backup did not finish."
        text += " Changes are paused. Restart Qorqbot."
    elif reason == "replaced":
        text = _replaced(runtime)
    else:
        text = "Changes have been paused since the last backup. " + (
            UNWRITABLE + " Changes open again by themselves." if reason == "unwritable" else "Restart Qorqbot.")
    return [{"id": f"paused:{reason}:{quiescer.paused_by or ''}", "kind": "paused", "text": text}]


def _held(runtime):
    capture = getattr(runtime, "maintenance_capture", None)
    return {} if capture is None else capture.held()


def view(runtime):
    held = _held(runtime)  # before the rows, so that one written in between is in both and not in neither
    found = rows(runtime.database)
    there = {row["id"] for row in found}
    if extra := [_capture_row(identity, capture) for identity, capture in held.items() if identity not in there]:
        found = sorted(found + extra, key=lambda row: row["created_at"], reverse=True)
    return {"notices": _paused_cards(runtime, found) + stored(found, lambda part: part_name(runtime, part))}


def close(runtime, identity):
    try:
        with runtime.application.writer_admission.writer(), runtime.database.transaction(operation="backup.notice") as uow:
            repository = uow.repository("backup_runs")
            row = repository.get(identity)
            if row is None and (capture := _held(runtime).get(identity)) is not None:
                _insert_capture(uow, runtime.database, runtime.maintenance_capture.maintenance.backups.destination / identity,
                                identity, capture)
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
