"""Commits each revision of a Table to a branch of its own in the Git repository of the operations root."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

from qorqut_system import private_files

from qorqut_operations.background.programs import ProgramResult
from qorqut_operations.contracts import DomainError, canonical_hash, utc_now
from qorqut_operations.storage.paths import registered_path
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.storage.safe_io import atomic_write

HISTORY_REF = "refs/heads/qorqut-tables"
OBJECT_ID = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")
IDENTITY = {f"GIT_{who}_{name}": value for who in ("AUTHOR", "COMMITTER")
            for name, value in (("NAME", "Qorqut"), ("EMAIL", "qorqut@localhost"))}


def children_of(table):
    return "crm_entries" if table["table_kind"] == "crm" else "data_rows"


def snapshot(table, children):
    """What a revision saves. For a general Table it stays as it was before there were CRM Tables."""
    if table["table_kind"] == "crm":
        return {"schema_version": 2, "table_kind": "crm", "table": table, "entries": children}
    return {"schema_version": 1, "table": {name: value for name, value in table.items() if name not in ("table_kind", "crm_config_json")},
            "rows": children}


def _bytes(state):
    return (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _failed(message, code="versioning_failed"):
    return DomainError(code, message)


class TableHistory:
    """``project_root(project_row)`` is the folder of a project. ``runner`` replaces ``subprocess.run``."""

    def __init__(self, database, operations_root, project_root, *, runner=None):
        self.database, self.root, self.project_root = database, Path(operations_root), project_root
        self.runner = runner or subprocess.run

    def location(self, project_id, table_id, uow):
        if project_id is None:
            return registered_path(self.root, f"files/tables/{table_id}.json")
        return self.project_root(uow.repository("projects").get(project_id, required=True)) / "tables" / f"{table_id}.json"

    def prepare(self, builder, table_id, identity, uow):
        path = self.location(builder.ctx.project_id, table_id, uow).relative_to(self.root).as_posix()
        builder.record("table_versions", identity, None, {
            "id": identity, "table_id": table_id, "actor_id": builder.ctx.principal_id, "operation": builder.operation, "path": path},
            action="capture_table_version", label="Table history snapshot")

    def capture(self, ctx, table, state, change, uow):
        uow.repository("table_versions", project_id=ctx.project_id).insert({
            **change.values, "table_revision": table["revision"], "sequence": uow.next_sequence("tables"), "snapshot_json": state,
            "snapshot_hash": canonical_hash(state), "created_at": utc_now()})

    def run(self, control, arguments):
        """The background program: commits the version and every earlier one of its scope that is not saved yet, in order."""
        project_id = control.project_id

        def version(uow, identity):
            return uow.repository("table_versions", project_id=project_id).get(identity, required=True)

        with self.database.read() as uow:
            wanted = version(uow, arguments["version_id"])
            pending = [identity for identity, in uow.connection.execute(
                "SELECT id FROM table_versions WHERE project_id IS ? AND sequence<=? AND git_commit IS NULL ORDER BY sequence",
                (project_id, wanted["sequence"]))]
        for identity in pending:
            control.check()
            with self.database.read() as uow:
                current = version(uow, identity)
            commit = self.commit(current, control)
            # When this is not reached, the next run finds the commit by its message.
            with self.database.transaction() as uow:
                uow.repository("table_versions", project_id=project_id).update(identity, {"git_commit": commit, "snapshot_json": None})
        self.project(wanted["table_id"], project_id)
        with self.database.read() as uow:
            saved = version(uow, wanted["id"])
        return ProgramResult(data={"version_id": saved["id"], "commit": saved["git_commit"], "ref": HISTORY_REF})

    def project(self, table_id, project_id):
        """Writes the file of the Table as it is now, which can be newer than the committed version."""
        with self.database.read() as uow:
            table = uow.repository("data_tables", project_id=project_id).get(table_id, required=True)
            children = uow.connection.execute(f"SELECT * FROM {children_of(table)} WHERE project_id IS ? AND table_id=? ORDER BY id",
                                              (project_id, table_id))
            state, path = snapshot(table, [decode_row(row) for row in children]), self.location(project_id, table_id, uow)
        atomic_write(registered_path(self.root, path), _bytes(state))

    def commit(self, version, control):
        """The id of the version's commit, which is made unless it exists."""
        state, path = version["snapshot_json"], version["path"]
        if state is None or canonical_hash(state) != version["snapshot_hash"]:
            raise _failed("Pending table snapshot is missing or changed")
        registered_path(self.root, path)
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")} | IDENTITY | {
            "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_DATE": version["created_at"], "GIT_COMMITTER_DATE": version["created_at"]}

        def git(*args, data=None, allowed=(0,)):
            control.check()
            try:
                done = self.runner(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(self.root), *args],
                                   input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                   timeout=min(30, control.remaining_seconds()))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise _failed("Git did not complete; the pending snapshot is retained") from exc
            if done.returncode not in allowed:
                raise _failed("Git failed; the pending snapshot is retained")
            return done.stdout.decode().strip()

        def object_id(value):
            if not OBJECT_ID.fullmatch(value):
                raise _failed("Git returned an invalid commit or tree")
            return value

        if Path(git("rev-parse", "--show-toplevel")) != self.root:
            raise _failed("Tables require the existing operations-root Git repository", "versioning_unavailable")
        if f"branch {HISTORY_REF}" in git("worktree", "list", "--porcelain", "-z").split("\0"):
            raise _failed("Table history must not be checked out", "versioning_unavailable")
        parent, marker = git("rev-parse", "--verify", HISTORY_REF, allowed=(0, 128)), f"Qorqut table version {version['id']}"
        if parent:
            found = git("log", "--format=%H", "--fixed-strings", f"--grep={marker}", "-1", object_id(parent))
            if found:
                if canonical_hash(json.loads(git("show", f"{object_id(found)}:{path}"))) != version["snapshot_hash"]:
                    raise _failed("Existing version marker has different table bytes")
                return found
        with private_files.temporary_folder(prefix="qorqut-table-index-") as folder:
            env["GIT_INDEX_FILE"] = str(Path(folder) / "index")
            git("read-tree", parent or "--empty")
            blob = object_id(git("hash-object", "-w", "--stdin", data=_bytes(state)))
            git("update-index", "--add", "--cacheinfo", "100644", blob, path)
            message = (f"{marker}\n\n{version['operation']} by {version['actor_id']}\n"
                       f"Table {version['table_id']} revision {version['table_revision']}\n")
            commit = object_id(git("commit-tree", object_id(git("write-tree")), *(("-p", parent) if parent else ()), data=message.encode()))
            git("update-ref", HISTORY_REF, commit, parent or "0" * len(commit))
        return commit
