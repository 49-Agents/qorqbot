"""One fixed nightly program: verified backup, exports, then optional Git history.

The backup needs a proven writer barrier that a background job cannot hold while it is itself a running
writer. ``run`` therefore durably requests the capture in its private receipt and yields with the existing
``ProgramPending``; ``maintenance_capture.MaintenanceCaptureService`` takes that request, captures the same
job's generation under ``runtime.recovery_quiescence()`` and records the verified result or its exact failure.
A later invocation of ``run`` verifies the sealed generation and continues exports, Git history and
retention, and returns the one final result. Nothing succeeds on enqueue.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import time

from qorqut_system import private_files

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_bytes, utc_now
from qorqut_operations.storage.executor import application_claim
from qorqut_operations.storage.paths import registered_path
from qorqut_operations.storage.safe_io import atomic_write
from .exports import build_exports, publish_exports
from .installation_parts import omissions_message
from .recovery import BackupStore, ROOT_AUTHORED, SKIP_DIRECTORIES, _identity, _private_snapshot


HISTORY_REF = "refs/heads/qorqut-history"
PROGRAM = "maintenance.nightly"
PENDING_SECONDS = 5  # how soon a yielded nightly job looks again for its capture
PROJECT_ENTRIES = frozenset({"CLAUDE.md", "README.md", ".gitignore", ".gitattributes",
    "context", "assets", "agents", "notes", "journal", "tasks",
    "log", "analytics", "learnings", "routines", "exports", "tables"})
PRIVATE_PARTS = SKIP_DIRECTORIES - {"exports"} | {"sessions", "transcripts", "logs", "cache", ".cache", "work", "code"}
OBJECT_ID = re.compile(r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")


def public_path(name, projects):
    parts = Path(name).parts
    if (not parts or Path(name).is_absolute() or ".." in parts or "\\" in name
            or any(part in PRIVATE_PARTS for part in parts)
            or any(part == ".env" or part.startswith(".env.") for part in parts)
            or any(parts[i:i + 2] == ('context', 'agent-memory') for i in range(len(parts) - 1))
            or parts[-1].endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db", ".log", ".pyc"))):
        return False
    if ".claude" in parts:
        position = parts.index(".claude")
        if parts[position + 1:position + 2] != ("skills",):
            return False
    for project in projects:
        folder = Path(project["root"]).parts
        if parts[:len(folder)] == folder:
            if parts[len(folder):len(folder) + 2] == ("context", "email"):
                return False
            return len(parts) > len(folder) and parts[len(folder)] in PROJECT_ENTRIES
    return parts[0] in (*ROOT_AUTHORED, "exports")


class GitVersioner:
    """Commit a saved generation on a separate branch; never touch the user's index."""

    def __init__(self, root, *, runner=None):
        self.root, self.runner = Path(root).resolve(strict=True), runner or subprocess.run

    def version(self, generation, metadata, bundle, state, save, control):
        generation = Path(generation)
        manifest = json.loads((generation / "authored/manifest.json").read_text(encoding="utf-8"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Qorqut", GIT_COMMITTER_NAME="Qorqut",
                   GIT_AUTHOR_EMAIL="qorqut@localhost", GIT_COMMITTER_EMAIL="qorqut@localhost",
                   GIT_AUTHOR_DATE=metadata["created_at"], GIT_COMMITTER_DATE=metadata["created_at"])

        def git(*arguments, data=None, allowed=(0,), strip=True):
            control.check()
            command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(self.root), *arguments]
            try:
                result = self.runner(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=env, timeout=min(120, control.remaining_seconds()))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise DomainError("versioning_failed", "Nightly Git operation did not complete") from exc
            if result.returncode not in allowed:
                raise DomainError("versioning_failed", "Nightly Git operation failed; backup and exports remain available")
            output = result.stdout.decode()
            return output.strip() if strip else output, result.returncode

        def oid(value):
            if not OBJECT_ID.fullmatch(value):
                raise DomainError("versioning_failed", "Git returned an invalid object identity")
            return value

        if Path(git("rev-parse", "--show-toplevel")[0]) != self.root:
            raise DomainError("versioning_unavailable", "Nightly versioning requires the operations root's existing Git repository")
        if "branch " + HISTORY_REF in git("worktree", "list", "--porcelain", "-z", strip=False)[0].split("\0"):
            raise DomainError("versioning_unavailable", "Nightly history must not be checked out in a working tree")
        current, code = git("rev-parse", "--verify", HISTORY_REF, allowed=(0, 128))
        current = oid(current) if code == 0 else None
        if "commit" not in state:
            # Continue the existing history on the new ref without rewriting or deleting it.
            legacy, legacy_code = git("rev-parse", "--verify", "refs/heads/bazarlyk-history", allowed=(0, 128)) if current is None else (None, 128)
            base = current or (oid(legacy) if legacy_code == 0 else oid(git("rev-parse", "--verify", "HEAD")[0]))
            with private_files.temporary_folder(folder=generation.parent, prefix=".nightly-index-") as temporary:
                env["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
                git("read-tree", base)
                tracked = git("ls-tree", "-r", "--name-only", "-z", base, strip=False)[0].split("\0")
                selected = set()
                with tarfile.open(generation / "authored/sources.tar", "r:") as archive:
                    for member in archive:
                        if not public_path(member.name, manifest["projects"]) or member.name in bundle.files:
                            continue
                        body = archive.extractfile(member).read()
                        blob = oid(git("hash-object", "-w", "--stdin", data=body)[0])
                        git("update-index", "--add", "--cacheinfo", "100755" if member.mode & 0o111 else "100644", blob, member.name)
                        selected.add(member.name)
                for name, body in sorted(bundle.files.items()):
                    if not public_path(name, manifest["projects"]):
                        raise DomainError("invalid_export", "Generated projection is outside versioning's explicit data paths")
                    blob = oid(git("hash-object", "-w", "--stdin", data=body)[0])
                    git("update-index", "--add", "--cacheinfo", "100644", blob, name)
                    selected.add(name)
                for name in tracked:
                    if name and public_path(name, manifest["projects"]) and name not in selected:
                        git("update-index", "--force-remove", "--", name)
                tree = oid(git("write-tree")[0])
                previous_tree = oid(git("rev-parse", base + "^{tree}")[0])
                if tree == previous_tree:
                    state.update(base_ref=current, base_commit=base, tree=tree, commit=base, changed=False)
                else:
                    message = f"Qorqut nightly snapshot {metadata['generation_id']}\n".encode()
                    commit = oid(git("commit-tree", tree, "-p", base, data=message)[0])
                    state.update(base_ref=current, base_commit=base, tree=tree, commit=commit, changed=True)
                save()
            env.pop("GIT_INDEX_FILE", None)
        commit = oid(state["commit"])
        if current != commit:
            if current != state["base_ref"]:
                raise DomainError("versioning_conflict", "Nightly history advanced; an older job cannot replace it")
            git("update-ref", HISTORY_REF, commit, current or "0" * len(commit))
        state["updated"] = True
        save()
        return {"enabled": True, "ref": HISTORY_REF, "commit": commit, "changed": state["changed"]}


class NightlyMaintenance:
    def __init__(self, database, paths, *, locks, extensions, backup_destination=None, git_enabled=False,
                 git_runner=None, clock=utc_now, wall_clock=time.time, check_place=lambda: None):
        """``check_place`` refuses a backup whose place is not right (``backup_place``), before anything is stopped for it."""
        if type(git_enabled) is not bool:
            raise ValueError("Git versioning must be explicitly enabled or disabled")
        self.database, self.paths, self.root = database, paths, paths.operations
        self.locks, self.check_place = locks, check_place
        self.backups = BackupStore(database, paths, backup_destination, extensions=extensions, clock=clock)
        self.git_enabled = git_enabled
        self.versioner = GitVersioner(self.root, runner=git_runner)
        self.wall_clock = wall_clock
        self.maintenance_capture = None

    def bind_runtime(self, runtime):
        """The capture service for ``runtime``; inert (no thread, no I/O) until its owner starts it."""
        from .maintenance_capture import MaintenanceCaptureService
        if self.maintenance_capture is not None:
            if self.maintenance_capture.runtime is not runtime:
                raise ValueError("Nightly maintenance is already bound to a different runtime")
            return self.maintenance_capture
        self.maintenance_capture = MaintenanceCaptureService(self, runtime)
        return self.maintenance_capture

    def configuration(self):
        return {"root": str(self.root), "backup_destination": str(self.backups.destination), "git_enabled": self.git_enabled}

    def receipt_directory(self):
        directory = registered_path(self.root, ".runtime/maintenance")
        private_files.make_private_folders(directory)
        return directory

    def receipt_path(self, generation):
        return registered_path(self.root, self.receipt_directory() / (_identity(generation) + ".json"))

    def read_receipt(self, generation):
        """The saved receipt of one job's generation, or ``None``; its identity and format must match."""
        receipt = self.receipt_path(generation)
        if not receipt.exists():
            return None
        state = json.loads(receipt.read_text(encoding="utf-8"))
        if state.get("schema_version") != 1 or state.get("generation_id") != generation:
            raise DomainError("invalid_backup", "Nightly recovery receipt has a different identity")
        return state

    def write_receipt(self, generation, state):
        atomic_write(self.receipt_path(generation), canonical_bytes(state) + b"\n")

    def _request(self, control):
        """The bounded capture request for this job: its authority bindings and one fixed deadline."""
        job, now = control.job, self.wall_clock()
        with control.service.database.read() as uow:
            installation = control.service.authority.installation(uow)
        return {"schema_version": 1, "job_id": job["id"], "kind": job["kind"], "installation": installation,
                "definition_digest": job["definition_ref_json"]["digest"], "principal_id": job["principal_id"],
                "arguments": {}, "requested_at": now, "deadline_at": now + control.remaining_seconds()}

    def _generation(self, generation, state, control, save):
        """The verified sealed generation, or ``ProgramPending`` while its requested capture has not completed."""
        capture = state.get("capture")
        if (self.backups.destination / generation).exists():
            metadata = self.backups.verify(generation)
            if capture is not None and capture["state"] != "complete":
                capture.update(state="complete", result={"checksum": metadata["database"]["checksum"],
                                                         "context": metadata["context"]["manifest_sha256"]})
                save()
            return metadata
        if capture is None:
            state["capture"] = {"state": "requested", "attempts": 0, "request": self._request(control)}
            save()
            if self.maintenance_capture is not None:
                self.maintenance_capture.wake()
            return ProgramPending(retry_after=PENDING_SECONDS)
        if capture["state"] == "failed":
            error = capture["error"]
            raise DomainError(error["code"], error["message"], retryable=bool(error.get("retryable")), details=error.get("details"))
        if capture["state"] == "complete":
            raise DomainError("invalid_backup", "The captured nightly generation is missing")
        if self.wall_clock() >= capture["request"]["deadline_at"]:
            error = DomainError("timeout", "The nightly backup capture did not complete within its time limit")
            capture.update(state="failed", error=error.to_dict(), ended_at=self.wall_clock())
            save()
            if self.maintenance_capture is not None:
                self.maintenance_capture.tell(generation, capture["request"])
            raise error
        return ProgramPending(retry_after=PENDING_SECONDS)

    def run(self, control, arguments):
        if arguments != {} or control.project_id is not None:
            raise DomainError("validation_error", "Nightly maintenance takes no arguments and runs only at installation scope")
        generation = _identity(control.job["id"])
        with application_claim(self.locks, generation):
            configuration = self.configuration()
            state = self.read_receipt(generation) or {"schema_version": 1, "generation_id": generation,
                "configuration": configuration, "versioning": {}}
            if "result" in state:
                return ProgramResult(data=state["result"])
            if state["configuration"] != configuration:
                raise DomainError("configuration_changed", "Resume this nightly job with its original configuration; new settings cannot expand its effects")

            def save():
                try:
                    self.write_receipt(generation, state)
                except OSError as error:
                    if self.maintenance_capture is not None:     # the owner is told of a backup that could not even be asked for
                        request = (state.get("capture") or {}).get("request") or {"requested_at": self.wall_clock()}
                        self.maintenance_capture.tell(generation, request, error)
                    raise

            save()
            control.check()
            metadata = self._generation(generation, state, control, save)
            if isinstance(metadata, ProgramPending):
                return metadata
            saved = self.backups.destination / generation
            with _private_snapshot(saved, metadata["database"]["checksum"]) as snapshot:
                bundle = build_exports(snapshot, self.paths)
            if bundle.fingerprint != metadata["exports"]["fingerprint"]:
                raise DomainError("invalid_backup", "Saved operational exports do not match their generation")
            control.check()
            exports = publish_exports(bundle, self.paths)
            versioning = (self.versioner.version(saved, metadata, bundle, state["versioning"], save, control)
                          if self.git_enabled else {"enabled": False})
            control.check()
            removed = self.backups.prune()
            result = {"generation": generation, "checksum": metadata["database"]["checksum"],
                "exports": {key: value for key, value in exports.items() if key != "changed"},
                "versioning": versioning, "retention": {"daily": 7, "weekly": 4, "removed": removed},
                **{key: metadata[key] for key in ("complete", "left_out", "not_recognised", "not_saved", "working")}}
            message = omissions_message(metadata["not_recognised"], metadata["not_saved"], "The job's result",
                                        metadata["working"])
            if message:
                result["stdout"] = message
            state["result"] = result
            save()
            return ProgramResult(data=result)
