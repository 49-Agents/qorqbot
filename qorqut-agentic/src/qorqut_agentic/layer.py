from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Mapping

from .authoring import Authoring
from .catalog_api import CatalogReader
from .changes import Changes
from .core import LayerContext
from .errors import AgenticError, RecoveryConflictError, StoreError
from .history import GitRunner, History
from .store import DB_NAME, LOCK_NAME, Store
from .tools import Tools
from .util import Clock, ensure, iso, matches, new_id, utc_now


def resolve_git(executable: str | os.PathLike[str] | None) -> str | None:
    if executable is None:
        return shutil.which("git")
    path = os.fspath(executable)
    ensure(os.path.isabs(path), "git_executable must be an absolute path", field="git_executable")
    return path


def _real(path: str | os.PathLike[str], field: str) -> Path:
    ensure(path is not None and os.fspath(path) != "", f"{field} is required", field=field)
    return Path(os.path.realpath(os.fspath(path)))


def _inside(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


class AgenticLayer:
    """An authoring root with its runtime state; made by ``initialize`` or ``open``."""

    def __init__(self, ctx: LayerContext) -> None:
        self._ctx = ctx
        self.root = ctx.root
        self.state = ctx.store.state_dir
        self.changes = Changes(ctx)
        self.authoring = Authoring(ctx, self.changes)
        self.history = History(ctx, self.changes, self.authoring)
        self.catalog = CatalogReader(ctx)
        self.tools = Tools(ctx)
        self._workflows = None
        from .overseer import Overseer  # it imports this module

        self.overseer = Overseer(ctx, lambda: self.workflows)

    @property
    def workflows(self):
        if self._workflows is None:
            from .workflows import Workflows
            self._workflows = Workflows(self._ctx, self.tools)
        return self._workflows

    @property
    def instance_id(self) -> str:
        with self._ctx.store.reader() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'instance_id'").fetchone()
        ensure(row and matches(r"inst_[0-9a-f]{32}\Z", row[0]), "the stored instance identity is missing or invalid",
               StoreError, code="state_mismatch")
        return row[0]

    @classmethod
    def migrate_state(cls, root: str | os.PathLike[str], state: str | os.PathLike[str], *,
                      clock: Clock | None = None) -> dict[str, object]:
        """Only for an instance that is stopped."""
        root_path, state_path = _real(root, "root"), _real(state, "state")
        ensure(root_path.is_dir() and not _inside(state_path, root_path) and not _inside(root_path, state_path),
               "invalid or overlapping authoring root and state", StoreError, code="invalid_state_path")
        return Store(state_path).migrate_to_current(str(root_path), iso((clock or utc_now)()))

    @classmethod
    def initialize(cls, root: str | os.PathLike[str], state: str | os.PathLike[str], *,
                   git_executable: str | os.PathLike[str] | None = None, git_user: Mapping[str, str] | None = None,
                   runtimes: Mapping[str, Any] | None = None, clock: Clock | None = None,
                   attribution_source: str = "caller_supplied") -> "AgenticLayer":
        """``root`` is missing, empty or the top of a Git working tree; ``git_user`` goes into its local configuration."""
        root_path, state_path = _real(root, "root"), _real(state, "state")

        def need(ok, message, code="invalid_root", **details):
            ensure(ok, message, StoreError, code=code, **details)

        both = {"root": str(root_path), "state": str(state_path)}
        need(not _inside(state_path, root_path), "the state path must be outside the authoring root", "invalid_state_path",
             **both)
        need(not _inside(root_path, state_path), "the authoring root must be outside the state path", **both)
        ensure(git_user is None or isinstance(git_user, Mapping) and set(git_user) == {"name", "email"}
               and all(isinstance(value, str) and value for value in git_user.values()),
               'git_user must be {"name": ..., "email": ...}', field="git_user")
        git = resolve_git(git_executable)
        store = Store(state_path)
        need(not store.exists(), f"{state_path} already holds an initialized store", "already_initialized",
             state=both["state"])
        ours = {DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", LOCK_NAME, "scratch"}
        need(not state_path.exists() or state_path.is_dir() and {child.name for child in state_path.iterdir()} <= ours,
             "the state path exists and is not an empty or partially initialized state directory", "invalid_state_path",
             state=both["state"])
        in_git = (root_path / ".git").exists()
        need(not root_path.exists() or root_path.is_dir(), "the authoring root is not a directory", root=both["root"])
        need(in_git or not root_path.exists() or not any(root_path.iterdir()),
             "the authoring root is a non-empty directory that is not a Git working tree; "
             "use an empty directory or run git init first", root=both["root"])
        runner = GitRunner(git, root_path, store.scratch_dir / "git-home")
        if in_git:
            top = runner.text(["rev-parse", "--show-toplevel"]).strip()
            need(Path(os.path.realpath(top)) == root_path,
                 "the authoring root is inside a Git working tree but is not its top level", root=both["root"], toplevel=top)
        else:
            root_path.mkdir(parents=True, exist_ok=True)
            runner.run(["init", "-q", "-b", "agentic"])
        for key in ("name", "email") if git_user is not None else ():
            runner.run(["config", "--local", "user." + key, git_user[key]])
        store.create(both["root"], iso((clock or utc_now)()), new_id("inst"))
        return cls._build(root_path, store, git, runtimes, clock, attribution_source)

    @classmethod
    def open(cls, root: str | os.PathLike[str], state: str | os.PathLike[str], *,
             git_executable: str | os.PathLike[str] | None = None, runtimes: Mapping[str, Any] | None = None,
             clock: Clock | None = None, attribution_source: str = "caller_supplied",
             rebind_root: bool = False) -> "AgenticLayer":
        """Creates and repairs nothing: after an interrupted change ``recovery_required`` is true."""
        root_path, state_path = _real(root, "root"), _real(state, "state")
        ensure(root_path.is_dir(), "the authoring root does not exist or is not a directory", StoreError,
               code="invalid_root", root=str(root_path))
        ensure(not _inside(state_path, root_path) and not _inside(root_path, state_path),
               "authoring root and runtime state must be separate", StoreError, code="invalid_state_path")
        store = Store(state_path)
        store.verify(str(root_path), rebind_root=rebind_root)
        return cls._build(root_path, store, resolve_git(git_executable), runtimes, clock, attribution_source)

    @classmethod
    def _build(cls, root: Path, store: Store, git: str | None, runtimes: Mapping[str, Any] | None,
               clock: Clock | None, attribution_source: str) -> "AgenticLayer":
        return cls(LayerContext(root=root, store=store, git_executable=git, runtimes=runtimes or {}, clock=clock,
                                attribution_source=attribution_source))

    @property
    def recovery_required(self) -> bool:
        return bool(self._ctx.pending_change_ids())

    def recovery_status(self) -> dict[str, Any]:
        return self.authoring.recovery_status()

    def recover(self) -> dict[str, Any]:
        return self.authoring.recover()

    # The next two serve the command of a stopped host. A running one finishes a publication by an operation of its own.
    def stopped_recovery_status(self) -> dict[str, Any]:
        with self._ctx.store.lock(exclusive=False):
            publications = self.overseer.applications.pending_publications()
            status = self.authoring.recovery_status()
        if not publications:
            return status
        return {"required": True, "resolvable": status["resolvable"] and not any(
            item["state"] == "conflict" for publication in publications for item in publication["files"]),
            "pending": publications + status["pending"]}

    def recover_stopped(self) -> dict[str, Any]:
        """Needs ``overseer.applications.configure_runtime`` when a publication is pending."""
        applications = self.overseer.applications
        with self._ctx.store.lock(exclusive=True):
            if not applications.pending_publications():
                return self.authoring.recover()
            # Publications go first: they need a clean worktree, and a finished change leaves its files uncommitted.
            changes = self.authoring.recovery_status()
            ensure(changes["resolvable"], "an interrupted change cannot be completed; nothing was changed",
                   RecoveryConflictError, conflicts=[
                       {"change_id": change["change_id"], **item} for change in changes["pending"]
                       for item in change["files"] if item["state"] == "conflict"])
            finished = [item["change_id"] for item in applications.recover_pending()]
            events = [self.changes.get(change_id)["change"] for change_id in finished]
            try:
                result = self.authoring.recover()
            except Exception as exc:
                raise AgenticError(
                    f"the interrupted publication is finished; the interrupted change is not and stays pending: {exc}",
                    code=getattr(exc, "code", "internal_error"),
                    details={**getattr(exc, "details", {}), "finished_change_ids": finished}) from exc
            return {"recovered": True, "changes": events + result["changes"],
                    "removed_temp_files": result["removed_temp_files"]}
