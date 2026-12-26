"""Offline addition of an already installed local connector; no download or package manager.

The native wrapper verifies and installs a local wheel bundle before this command.
This coordinator preserves the existing selection, holds instance ownership, and
uses the existing additive schema and managed Agentic update implementations.
An interrupted install fences startup until this exact operation is resumed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

from qorqut.agentic import managed_plan, managed_update
from qorqut.agentic.installation import open_installation
from qorqut.extensions import installed_selection
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import fsync_directory, read_private_file, require_private_directory, write_private_file
from qorqut.service.ownership import InstanceOwnership
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError, canonical_hash

from . import agentic_migration as storage

JOURNAL = "extension-install.json"
MAX_JOURNAL = 128 * 1024 * 1024
PHASES = {"prepared", "backed-up", "schema-applied", "managed-applied", "complete"}
_fault_hook = lambda _phase: None


def _read(path):
    return json.loads(read_private_file(path, max_bytes=MAX_JOURNAL))


def _save(path, value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    temporary = write_private_file(path.parent, ".extension-install-" + uuid.uuid4().hex, raw)
    try:
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def require_complete(paths):
    journal = paths.instance_root / "config" / JOURNAL
    if os.path.lexists(journal) and _read(journal).get("phase") != "complete":
        raise DomainError("extension_install_incomplete",
                          "Resume the interrupted local extension installation before starting Qorqbot")


def _sha256(path, *, sync=False):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if sync:
            os.fsync(stream.fileno())
    return digest


def _backup(paths, directory, transition, configuration):
    directory.mkdir(mode=0o700)
    with Store(paths.agentic_runtime).lock(exclusive=True, timeout=10):
        connection = storage._connect(paths.database, "ro")
        try:
            database = storage._publish_backup(connection, directory / "operations.sqlite3", transition)
        finally:
            connection.close()
        # Managed state was validated by the planner; it is preserved here and never restored automatically.
        for name, source in (("agentic-tree", paths.agentic_root), ("agentic-runtime", paths.agentic_runtime)):
            if any(path.is_symlink() for path in source.rglob("*")):
                raise DomainError("invalid_installation", "Managed backup contains a symlink")
            shutil.copytree(source, directory / name)
        _save(directory / "extensions.json", configuration)
        files = {str(path.relative_to(directory)): _sha256(path, sync=True)
                 for path in sorted(directory.rglob("*")) if path.is_file()}
        _save(directory / "backup.json", {"operations": database, "state": "complete", "files": files})


def _ensure_backup(paths, backup, transition, configuration):
    if backup.exists() and not (backup / "backup.json").exists():
        # Nothing has changed yet: keep the interrupted copy and make a fresh one.
        backup.rename(backup.with_name(backup.name + ".incomplete-" + uuid.uuid4().hex))
    if not backup.exists():
        _backup(paths, backup, transition, configuration)
        return
    saved = _read(backup / "backup.json")
    if saved.get("state") != "complete":
        raise DomainError("invalid_backup", "Inspect the incomplete extension backup before resuming")
    if _sha256(backup / "operations.sqlite3") != saved["operations"]["sha256"]:
        raise DomainError("invalid_backup", "Extension backup checksum changed")
    for name, expected in saved["files"].items():
        file = backup / name
        if Path(name).is_absolute() or ".." in Path(name).parts or file.is_symlink():
            raise DomainError("invalid_backup", "Extension backup file changed")
        if _sha256(file) != expected:
            raise DomainError("invalid_backup", "Extension backup file checksum changed")


def _plan(paths, config, export_root, request):
    """The first journal state of a new addition."""
    current = _read(config / "extensions.json")
    previous = installed_selection(current)
    target = {"extensions": [*current["extensions"], request["entry"]]}
    selected = installed_selection(target)
    if not set(previous.ids) < set(selected.ids) or len(selected.ids) != len(previous.ids) + 1:
        raise DomainError("invalid_installation", "Install can only add one absent connector")
    schema = storage.prepare_extension_storage(paths, previous=previous, selected=selected)
    plan = managed_plan.prepare(paths, export_root, selected.ids, install_extensions=True)
    if not plan["complete"] or plan["conflicts"]:
        raise DomainError("import_conflict",
                          "Managed instructions have unresolved conflicts: " + json.dumps(plan["conflicts"]),
                          details={"conflicts": plan["conflicts"]})
    identity = canonical_hash({"request": request, "before": current, "schema": schema["plan_digest"],
                               "managed": plan["plan_digest"]})
    backups = require_private_directory(paths.instance_root / "extension-backups", create=True)
    return {"format": 1, "phase": "prepared", "id": identity, "request": request, "before": current, "after": target,
            "schema": schema, "managed": managed_plan.public_plan(plan), "backup": str(backups / identity)}


def install(paths, export_root, entry, *, bundle_sha256, resume=False):
    """Add one installed factory to a stopped instance; existing entries and their configs stay as they are."""
    if not re.fullmatch(r"[0-9a-f]{64}", bundle_sha256):
        raise DomainError("invalid_installation", "A verified local bundle SHA-256 is required")
    if not isinstance(entry, dict) or set(entry) != {"factory", "config"}:
        raise DomainError("invalid_installation", "One explicit factory and config are required")
    export_root = Path(export_root).resolve(strict=True)
    config = require_private_directory(paths.instance_root / "config")
    if any(directory.is_symlink() for directory in (paths.instance_root, config, *config.parents)):
        raise DomainError("invalid_installation", "Extension installation paths cannot cross a symlink")
    journal = config / JOURNAL
    owner = InstanceOwnership(paths).acquire()
    try:
        existing = _read(journal) if journal.exists() else None
        request = {"entry": entry, "bundle_sha256": bundle_sha256, "export_root": str(export_root)}
        if existing and existing.get("phase") != "complete":
            if not resume or existing.get("request") != request:
                raise DomainError("extension_install_incomplete", "Resume the exact saved extension installation")
            state = existing
        elif existing and existing.get("request") == request:
            state = existing
        else:
            if resume:
                raise DomainError("invalid_installation", "There is no matching interrupted installation")
            state = _plan(paths, config, export_root, request)
            _save(journal, state)
        if (state.get("format") != 1 or state.get("phase") not in PHASES
                or state.get("after") != {"extensions": [*state["before"]["extensions"], entry]}):
            raise DomainError("operation_conflict", "Extension installation journal is inconsistent")
        previous, selected = installed_selection(state["before"]), installed_selection(state["after"])
        accepted = {"managed-applied": (state["before"], state["after"]), "complete": (state["after"],)}
        if _read(config / "extensions.json") not in accepted.get(state["phase"], (state["before"],)):
            raise DomainError("operation_conflict", "Extension configuration changed during installation")
        transition = storage.extension_transition(previous, selected,
                                                  tables=storage._recorded_tables(paths, untouched=True))
        storage._validated_plan(paths, state["schema"], transition)
        managed_plan.validate_plan(paths, state["managed"])
        backup = Path(state["backup"])
        if backup != paths.instance_root / "extension-backups" / state["id"]:
            raise DomainError("operation_conflict", "Extension backup path changed")

        def reached(phase):
            state["phase"] = phase
            _save(journal, state)
            _fault_hook(phase)

        if state["phase"] == "complete":
            open_installation(paths, selected.ids)
            storage.Database(paths.database, assembly=transition.target).validate_snapshot(paths.database)
            return state["result"]
        if state["phase"] == "prepared":
            _ensure_backup(paths, backup, transition, state["before"])
            reached("backed-up")
        if state["phase"] == "backed-up":
            owner.verify()
            before = backup / "schema-before.sqlite3"
            if before.exists():  # a failed DDL transaction may have left a verified backup: never replace it
                before = backup / ("schema-before-" + uuid.uuid4().hex + ".sqlite3")
            state["storage_result"] = storage.apply_extension_storage(
                paths, state["schema"], previous=previous, selected=selected, backup=before, ownership=owner)
            reached("schema-applied")
        if state["phase"] == "schema-applied":
            owner.verify()
            state["managed_result"] = managed_update.apply(paths, state["managed"], attribution={
                "actor_id": "local-extension-installer", "actor_kind": "human",
                "reason": "Install local optional connector"})
            reached("managed-applied")
        if state["phase"] == "managed-applied":
            owner.verify()
            open_installation(paths, selected.ids)
            storage.Database(paths.database, assembly=transition.target).validate_snapshot(paths.database)
            _save(config / "extensions.json", state["after"])
            _fault_hook("config-published")
            state["result"] = {"state": "installed", "extensions": list(selected.ids), "backup": str(backup),
                               "bundle_sha256": bundle_sha256, "schema": state["schema"]["target"]}
            state["phase"] = "complete"
            _save(backup / JOURNAL, state)
            _save(journal, state)
        return state["result"]
    finally:
        owner.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--prepared-root", "--instance-root"):
        parser.add_argument(option, type=Path, required=True)
    parser.add_argument("--factory", required=True)
    parser.add_argument("--config", type=Path, help="Private JSON object for this connector (default {})")
    parser.add_argument("--bundle-sha256", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    from .initialize import load_prepared
    _, _, components = load_prepared(args.prepared_root)
    result = install(InstancePaths(args.instance_root, components), args.prepared_root / "src",
                     {"factory": args.factory, "config": _read(args.config) if args.config else {}},
                     bundle_sha256=args.bundle_sha256, resume=args.resume)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DomainError, OSError, ValueError) as error:
        print("Extension installation refused or interrupted: " + str(error), file=sys.stderr)
        raise SystemExit(1)
