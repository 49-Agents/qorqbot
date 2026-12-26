import argparse
from contextlib import closing
import os
from pathlib import Path

from qorqut_operations.contracts import DomainError, new_id

from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.service.ownership import InstanceOwnership

from . import backup_notices, backup_place, installation_parts, maintenance_gate
from .recovery import BackupStore
from .restore import add_place_arguments, answer, paths_of

SECRETS = "The folder holds secrets and is not encrypted. Keep it in a place that only you can read."
SESSION = "An agent session is still open. Start Qorqbot, close the open sessions, stop Qorqbot, then make the backup again."


def backup(paths, folder):
    from qorqut.service.main import assemble
    folder = backup_place.chosen(paths, folder)
    if not paths.database.is_file():
        raise DomainError("not_found", "Qorqbot is not set up in this folder yet, so there is nothing to back up.")
    InstanceOwnership(paths).acquire().release()  # a running Qorqbot refuses here, before anything is composed
    # Composed as for a start and never started: only so is every writer known that the backup has to stop.
    runtime = assemble(paths.component("app").parent.parent, paths=paths, origins=["http://127.0.0.1"],
                       endpoint="http://127.0.0.1/mcp",
                       extensions=effective_selection(paths.instance_root / "config/extensions.json")).state.runtime
    generation = new_id()
    with (closing(runtime.database), closing(runtime.domains.shared_context), runtime.owned_preparation(),
          runtime.recovery_quiescence(backup_id=generation) as proof):
        saved = BackupStore(runtime.database, paths, folder, extensions=runtime.selection).create(generation, barrier=proof)
    left_out = installation_parts.for_the_owner(saved["left_out"])
    text = [f"The backup is made and checked: {folder / saved['generation_id']}", SECRETS,
            left_out and "Not in the backup, and what to do after a restore:",
            *(f"- {row['name']}. {row['what_to_do']}" for row in left_out),
            installation_parts.omissions_message(saved["not_recognised"], saved["not_saved"],
                                                 "The file generation.json in the backup", saved["working"]),
            backup_place.told(paths)]
    return {**{key: saved[key] for key in ("generation_id", "created_at", "complete", "left_out", "not_recognised", "not_saved",
                                           "working")}, "folder": str(folder), "text": "\n".join(filter(None, text))}


def _failed(paths, error):
    found = error.to_dict()
    details = found.get("details") or {}
    if error.code == "instance_in_use":
        return "Qorqbot is running. Stop it first, then make the backup."
    if error.code in ("agent_sessions_open", "sessions_opening") or details.get("open_session"):
        return SESSION
    if error.code == "maintenance" and (advice := maintenance_gate.advice(paths)):
        return advice
    reason = backup_notices._reason(found, details)
    if reason and error.code == "invalid_configuration" and "owner_message" in details:  # the folder was refused; nothing began
        return reason.strip()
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

    def work():
        nonlocal paths
        paths = paths_of(options, ("app", "dashboard"))
        return backup(paths, Path(os.path.abspath(options.to)))

    return answer("backup", work,
                  lambda error: {**error.to_dict(), "message": _failed(paths, error) if paths else error.message})


if __name__ == "__main__":
    raise SystemExit(main())
