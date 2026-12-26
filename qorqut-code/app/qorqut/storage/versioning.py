import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import time

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_bytes, utc_now
from qorqut_operations.storage.executor import application_claim
from qorqut_operations.storage.paths import registered_path
from qorqut_operations.storage.safe_io import atomic_write
from qorqut_system import private_files

from . import maintenance_capture
from .exports import build_exports, publish_exports
from .installation_parts import omissions_message
from .recovery import ROOT_AUTHORED, SKIP_DIRECTORIES, BackupStore, _identity, _private_snapshot

HISTORY_REF = "refs/heads/qorqut-history"
_PENDING_SECONDS = 5  # until a job that yielded looks for its capture again
_PROJECT_ENTRIES = frozenset({"CLAUDE.md", "README.md", ".gitignore", ".gitattributes", "context", "assets", "agents", "notes",
                              "journal", "tasks", "log", "analytics", "learnings", "routines", "exports", "tables"})
_PRIVATE_PARTS = SKIP_DIRECTORIES - {"exports"} | {"sessions", "transcripts", "logs", "cache", ".cache", "work", "code"}


def public_path(name, projects):
    """``name`` is below the operations root."""
    parts = Path(name).parts
    if (not parts or Path(name).is_absolute() or ".." in parts or "\\" in name or _PRIVATE_PARTS.intersection(parts)
            or any(part == ".env" or part.startswith(".env.") for part in parts)
            or ("context", "agent-memory") in zip(parts, parts[1:])
            or ".claude" in parts and parts[parts.index(".claude") + 1:][:1] != ("skills",)
            or parts[-1].endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db", ".log", ".pyc"))):
        return False
    for project in projects:
        folder = Path(project["root"]).parts
        if parts[:len(folder)] == folder:
            below = parts[len(folder):]
            return bool(below) and below[0] in _PROJECT_ENTRIES and below[:2] != ("context", "email")
    return parts[0] in (*ROOT_AUTHORED, "exports")


class GitVersioner:
    def __init__(self, root, *, runner=None):
        self.root, self.runner = Path(root).resolve(strict=True), runner or subprocess.run

    def version(self, generation, metadata, bundle, state, save, control):
        """``state`` is kept by ``save()``, so that a job that was cut off goes on from it."""
        generation = Path(generation)
        projects = json.loads((generation / "authored/manifest.json").read_text(encoding="utf-8"))["projects"]
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {"GIT_TERMINAL_PROMPT": "0"}
        for role in ("GIT_AUTHOR_", "GIT_COMMITTER_"):
            env |= {role + "NAME": "Qorqut", role + "EMAIL": "qorqut@localhost", role + "DATE": metadata["created_at"]}

        def git(*arguments, data=None, optional=False):
            """``None`` for an ``optional`` reference that is not there."""
            control.check()
            try:
                done = self.runner(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(self.root),
                                    *arguments], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                   timeout=min(120, control.remaining_seconds()))
            except (OSError, subprocess.TimeoutExpired) as error:
                raise DomainError("versioning_failed", "Nightly Git operation did not complete") from error
            if optional and done.returncode == 128:
                return None
            if done.returncode:
                raise DomainError("versioning_failed", "Nightly Git operation failed; backup and exports remain available")
            return done.stdout.decode()

        def checked(identity):
            if not re.fullmatch("[a-f0-9]{40}([a-f0-9]{24})?", identity):
                raise DomainError("versioning_failed", "Git returned an invalid object identity")
            return identity

        def oid(*arguments, **options):
            output = git(*arguments, **options)
            return None if output is None else checked(output.strip())

        def stage(name, body, mode="100644"):
            git("update-index", "--add", "--replace", "--cacheinfo", mode, oid("hash-object", "-w", "--stdin", data=body), name)
            staged.add(name)

        if Path(git("rev-parse", "--show-toplevel").strip()) != self.root:
            raise DomainError("versioning_unavailable", "Nightly versioning requires the operations root's existing Git repository")
        if "branch " + HISTORY_REF in git("worktree", "list", "--porcelain", "-z").split("\0"):
            raise DomainError("versioning_unavailable", "Nightly history must not be checked out in a working tree")
        current = oid("rev-parse", "--verify", HISTORY_REF, optional=True)
        if "commit" not in state:
            # The history of an earlier version goes on under the new name.
            base = (current or oid("rev-parse", "--verify", "refs/heads/bazarlyk-history", optional=True)
                    or oid("rev-parse", "--verify", "HEAD"))
            with private_files.temporary_folder(folder=generation.parent, prefix=".nightly-index-") as temporary:
                env["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
                git("read-tree", base)
                tracked, staged = git("ls-tree", "-r", "--name-only", "-z", base).split("\0"), set()
                with tarfile.open(generation / "authored/sources.tar", "r:") as archive:
                    for member in archive:
                        if public_path(member.name, projects) and member.name not in bundle.files:
                            stage(member.name, archive.extractfile(member).read(), "100755" if member.mode & 0o111 else "100644")
                for name, body in sorted(bundle.files.items()):
                    if not public_path(name, projects):
                        raise DomainError("invalid_export", "Generated projection is outside versioning's explicit data paths")
                    stage(name, body)
                for name in tracked:
                    if name and name not in staged and public_path(name, projects):
                        git("update-index", "--force-remove", "--", name)
                tree = oid("write-tree")
                changed = tree != oid("rev-parse", base + "^{tree}")
                commit = oid("commit-tree", tree, "-p", base,
                             data=f"Qorqut nightly snapshot {metadata['generation_id']}\n".encode()) if changed else base
                state.update(base_ref=current, base_commit=base, tree=tree, commit=commit, changed=changed)
                save()
            del env["GIT_INDEX_FILE"]
        commit = checked(state["commit"])
        if current != commit:
            if current != state["base_ref"]:
                raise DomainError("versioning_conflict", "Nightly history advanced; an older job cannot replace it")
            git("update-ref", HISTORY_REF, commit, current or "0" * len(commit))
        state["updated"] = True
        save()
        return {"enabled": True, "ref": HISTORY_REF, "commit": commit, "changed": state["changed"]}


class NightlyMaintenance:
    def __init__(self, database, paths, *, locks, extensions, backup_destination=None, git_enabled=False, git_runner=None,
                 clock=utc_now, wall_clock=time.time, check_place=lambda: None):
        if type(git_enabled) is not bool:
            raise ValueError("Git versioning must be explicitly enabled or disabled")
        self.database, self.paths, self.root, self.locks = database, paths, paths.operations, locks
        self.backups = BackupStore(database, paths, backup_destination, extensions=extensions, clock=clock)
        self.git_enabled, self.versioner = git_enabled, GitVersioner(self.root, runner=git_runner)
        self.wall_clock, self.check_place, self.maintenance_capture = wall_clock, check_place, None

    def bind_runtime(self, runtime):
        if self.maintenance_capture is None:
            self.maintenance_capture = maintenance_capture.MaintenanceCaptureService(self, runtime)
        elif self.maintenance_capture.runtime is not runtime:
            raise ValueError("Nightly maintenance is already bound to a different runtime")
        return self.maintenance_capture

    def configuration(self):
        return {"root": str(self.root), "backup_destination": str(self.backups.destination), "git_enabled": self.git_enabled}

    def receipt_directory(self):
        folder = registered_path(self.root, ".runtime/maintenance")
        private_files.make_private_folders(folder)
        return folder

    def receipt_path(self, generation):
        return registered_path(self.root, self.receipt_directory() / f"{_identity(generation)}.json")

    def read_receipt(self, generation):
        path = self.receipt_path(generation)
        if not path.exists():
            return None
        state = json.loads(path.read_text(encoding="utf-8"))
        if (state.get("schema_version"), state.get("generation_id")) != (1, generation):
            raise DomainError("invalid_backup", "Nightly recovery receipt has a different identity")
        return state

    def write_receipt(self, generation, state):
        atomic_write(self.receipt_path(generation), canonical_bytes(state) + b"\n")

    def _request(self, control):
        job, now = control.job, self.wall_clock()
        with control.service.database.read() as uow:
            installation = control.service.authority.installation(uow)
        return {"schema_version": 1, "job_id": job["id"], "kind": job["kind"], "installation": installation,
                "definition_digest": job["definition_ref_json"]["digest"], "principal_id": job["principal_id"], "arguments": {},
                "requested_at": now, "deadline_at": now + control.remaining_seconds()}

    def _sealed(self, generation, state, control, save):
        """``None`` while the capture is still to come."""
        capture, service = state.get("capture"), self.maintenance_capture
        if (self.backups.destination / generation).exists():
            metadata = self.backups.verify(generation)
            if capture is not None and capture["state"] != "complete":
                capture.update(state="complete", result=maintenance_capture.capture_result(metadata))
                save()
            return metadata
        if capture is None:
            state["capture"] = {"state": "requested", "attempts": 0, "request": self._request(control)}
            save()
            if service is not None:
                service.wake()
        elif capture["state"] == "failed":
            error = capture["error"]
            raise DomainError(error["code"], error["message"], retryable=bool(error.get("retryable")), details=error.get("details"))
        elif capture["state"] == "complete":
            raise DomainError("invalid_backup", "The captured nightly generation is missing")
        elif self.wall_clock() >= capture["request"]["deadline_at"]:
            error = maintenance_capture.capture_timeout()
            capture.update(state="failed", error=error.to_dict(), ended_at=self.wall_clock())
            save()
            if service is not None:
                service.tell(generation, capture["request"])
            raise error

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
                raise maintenance_capture.configuration_changed()

            def save():
                try:
                    self.write_receipt(generation, state)
                except OSError as error:
                    if self.maintenance_capture is not None:
                        request = (state.get("capture") or {}).get("request") or {"requested_at": self.wall_clock()}
                        self.maintenance_capture.tell(generation, request, error)
                    raise

            save()
            control.check()
            metadata = self._sealed(generation, state, control, save)
            if metadata is None:
                return ProgramPending(retry_after=_PENDING_SECONDS)
            folder, checksum = self.backups.destination / generation, metadata["database"]["checksum"]
            with _private_snapshot(folder, checksum) as snapshot:
                bundle = build_exports(snapshot, self.paths)
            if bundle.fingerprint != metadata["exports"]["fingerprint"]:
                raise DomainError("invalid_backup", "Saved operational exports do not match their generation")
            control.check()
            exports = publish_exports(bundle, self.paths)
            versioning = {"enabled": False}
            if self.git_enabled:
                versioning = self.versioner.version(folder, metadata, bundle, state["versioning"], save, control)
            control.check()
            result = {"generation": generation, "checksum": checksum,
                      "exports": {key: exports[key] for key in ("fingerprint", "record_counts")}, "versioning": versioning,
                      "retention": {"daily": 7, "weekly": 4, "removed": self.backups.prune()},
                      **{key: metadata[key] for key in ("complete", "left_out", "not_recognised", "not_saved", "working")}}
            message = omissions_message(metadata["not_recognised"], metadata["not_saved"], "The job's result", metadata["working"])
            if message:
                result["stdout"] = message
            state["result"] = result
            save()
            return ProgramResult(data=result)
