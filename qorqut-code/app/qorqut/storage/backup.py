"""Make one backup of a stopped installation in a folder outside it, as the nightly job makes it, and check it.

    python -m qorqut.storage.backup --instance-root ROOT --prepared-root RUNTIME --to FOLDER

It owns the installation from before the first write until the copy is checked, so no start can run beside it."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from qorqut_operations.contracts import DomainError, new_id
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.service.ownership import InstanceOwnership
from . import backup_notices, backup_place, installation_parts, maintenance_gate
from .recovery import BackupStore
from .restore import add_place_arguments, paths_of

SECRETS = "The folder holds secrets and is not encrypted. Keep it in a place that only you can read."
SESSION = "An agent session is still open. Start Qorqbot, close the open sessions, stop Qorqbot, then make the backup again."


def backup(paths, folder):
    """Make and check the backup. Returns the generation's metadata."""
    from qorqut.service.main import assemble
    folder = backup_place.chosen(paths, folder)
    if not paths.database.is_file():
        raise DomainError("not_found", "Qorqbot is not set up in this folder yet, so there is nothing to back up.")
    InstanceOwnership(paths).acquire().release()        # a running Qorqbot refuses before anything is composed
    selection = effective_selection(paths.instance_root / "config/extensions.json")
    # The service as it is composed for a start, and never started: only that composition knows every writer that the
    # nightly job's window stops.
    runtime = assemble(paths.component("app").parent.parent, paths=paths, origins=["http://127.0.0.1"],
                       endpoint="http://127.0.0.1/mcp", extensions=selection).state.runtime
    generation = new_id()
    try:
        with runtime.owned_preparation(), runtime.recovery_quiescence(backup_id=generation) as proof:
            store = BackupStore(runtime.database, paths, folder, extensions=runtime.selection)
            return folder, store.create(generation, barrier=proof)
    finally:
        runtime.domains.shared_context.close()
        runtime.database.close()


def _told(paths, folder, saved):
    left_out = installation_parts.for_the_owner(saved["left_out"])
    return "\n".join(line for line in (
        f"The backup is made and checked: {folder / saved['generation_id']}", SECRETS,
        *(["Not in the backup, and what to do after a restore:", *(f"- {row['name']}. {row['what_to_do']}" for row in left_out)]
          if left_out else []),
        installation_parts.omissions_message(saved["not_recognised"], saved["not_saved"], "The file generation.json in the backup",
                                             saved["working"]),
        backup_place.told(paths)) if line)


def _failed(paths, error):
    """Why there is no backup, in the words of the dashboard's card where it has some."""
    found = error.to_dict()
    details = found.get("details") or {}
    if error.code == "instance_in_use":
        return "Qorqbot is running. Stop it first, then make the backup."
    if error.code in (backup_notices.SESSION_OPEN, backup_notices.SESSION_OPENING) or details.get("open_session"):
        return SESSION
    if error.code == "maintenance" and (advice := maintenance_gate.advice(paths)):
        return advice
    if (reason := backup_notices._reason(found, details)) and "owner_message" in details and error.code == "invalid_configuration":
        return reason.strip()                                       # a refused folder; nothing was begun
    return f"The backup did not finish.{reason or ' ' + error.message}"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="backup", allow_abbrev=False,
                                     description="Make one backup of the stopped Qorqbot in a folder outside it.")
    add_place_arguments(parser)
    parser.add_argument("--to", type=Path, required=True, metavar="FOLDER", help="a folder for backups only, best on another disk")
    options = parser.parse_args(argv)
    if options.instance_root is None:
        parser.error("--instance-root is needed")
    paths = None
    try:
        with private_files.private_umask():
            paths = paths_of(options, ("app", "dashboard"))
            folder, saved = backup(paths, Path(os.path.abspath(options.to)))
            result = {**{key: saved[key] for key in ("generation_id", "created_at", "complete", "left_out", "not_recognised",
                                                     "not_saved", "working")}, "folder": str(folder), "text": _told(paths, folder, saved)}
            answer, status = {"ok": True, "result": result}, 0
    except DomainError as error:
        answer = {"ok": False, "error": {**error.to_dict(), "message": _failed(paths, error) if paths else error.message}}
        status = 1
    except (OSError, ValueError, LayerError, sqlite3.Error) as error:
        answer, status = {"ok": False, "error": {"code": "backup_failed", "message": f"The backup did not finish: {error}"}}, 1
    json.dump(answer, sys.stdout)
    sys.stdout.write("\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
