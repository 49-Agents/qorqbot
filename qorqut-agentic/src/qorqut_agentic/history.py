from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from qorqut_system import programs

from .authoring import Authoring, FileOp, file_mode
from .changes import Changes
from .core import LayerContext
from .errors import GitError, NotFoundError
from .files import split_path
from .layout import require_editable
from .util import ensure, is_int, is_text, sha256_hex

MAX_UNTRACKED_DIFFS = 200
_GIT_OPTIONS = [part for setting in (
    "core.fsmonitor=false", "core.hooksPath=/dev/null", "core.pager=cat", "core.quotepath=off", "core.untrackedCache=false",
    "commit.gpgsign=false", "gc.auto=0", "maintenance.auto=false", "advice.detachedHead=false") for part in ("-c", setting)]


class GitRunner:
    """Runs one Git program on ``root`` without the user's configuration, hooks, filters or prompts."""

    def __init__(self, executable: str | None, root: Path | str, home: Path | str) -> None:
        self.executable = executable
        self.root = os.fspath(root)
        self.home = os.fspath(home)

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"PATH": programs.system_path(), "HOME": self.home, "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1",
                "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1", "LC_ALL": "C", **(extra or {}),
                # Last, so that nothing lets Git find a repository above the root.
                "GIT_CEILING_DIRECTORIES": os.path.dirname(os.path.realpath(self.root))}

    def run(self, args: list[str], *, input: bytes | None = None, check: bool = True, ok_codes: tuple[int, ...] = (0,),
            env: dict[str, str] | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[bytes]:
        ensure(self.executable, "no Git executable is configured", GitError, code="git_unavailable")

        def git(*arguments, extra=env, **options):
            return subprocess.run([self.executable, "-C", self.root, *_GIT_OPTIONS, *arguments], capture_output=True,
                                  env=self.env(extra), timeout=timeout, check=False, **options)

        try:
            if args[:1] != ["init"]:
                top = git("rev-parse", "--show-toplevel")
                found = os.fsdecode(top.stdout).rstrip("\n")
                ensure(top.returncode == 0 and os.path.realpath(found) == os.path.realpath(self.root),
                       "the authoring root is not the top level of a usable Git working tree", GitError, root=self.root)
            # A repository's own filters are programs, like its hooks.
            filters = git("config", "--local", "--name-only", "--null", "--get-regexp",
                          r"^filter\..*\.(clean|smudge|process|required)$", extra=None)
            disabled = [part for key in _fields(filters.stdout)
                        for part in ("-c", key + ("=false" if key.endswith(".required") else "="))]
            done = git(*disabled, *args, input=input)
        except FileNotFoundError as exc:
            raise GitError(f"the Git executable cannot be run: {exc}", code="git_unavailable",
                           details={"executable": self.executable}) from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError("git timed out", details={"args": args[:1], "timeout_seconds": timeout}) from exc
        if check and done.returncode not in ok_codes:
            raise GitError(f"git {args[0]} failed with exit code {done.returncode}", details={
                "args": args[:1], "returncode": done.returncode, "stderr": done.stderr.decode("utf-8", "replace")[:2000]})
        return done

    def text(self, args: list[str], **kwargs: Any) -> str:
        return self.run(args, **kwargs).stdout.decode("utf-8", "replace")


def _fields(output):
    return [field for field in output.decode("utf-8", "replace").split("\0") if field]


def _check_paths(paths):
    if paths is None:
        return []
    ensure(isinstance(paths, list) and paths, "paths must be a non-empty list of paths when given")
    for path in paths:
        split_path(path, field="paths")
    return list(dict.fromkeys(paths))


class History:
    def __init__(self, ctx: LayerContext, changes: Changes, authoring: Authoring) -> None:
        self.ctx = ctx
        self.changes = changes
        self.authoring = authoring
        self.git = GitRunner(ctx.git_executable, ctx.root, ctx.store.scratch_dir / "git-home")

    def _commit_id(self, *arguments):
        found = self.git.run(["rev-parse", "--verify", "--quiet", *arguments], check=False)
        return found.stdout.decode().strip() if found.returncode == 0 else None

    def _head(self) -> str | None:
        return self._commit_id("HEAD^{commit}")

    def _resolve(self, revision, field="revision"):
        ensure(is_text(revision, 200) and not revision.startswith("-")
               and all(ch > " " and ch != "\x7f" for ch in revision),
               f"{field} must be a revision name or object ID", field=field)
        commit = self._commit_id("--end-of-options", revision + "^{commit}")
        ensure(commit is not None, f"no commit matches {revision!r}", NotFoundError, revision=revision)
        return commit

    def status(self) -> dict[str, Any]:
        branch = head = None
        entries = []
        records = iter(_fields(self.git.run(
            ["status", "--porcelain=v2", "--branch", "--untracked-files=all", "-z"]).stdout))
        for record in records:
            kind, _, rest = record.partition(" ")
            if kind == "#":
                name, _, value = rest.partition(" ")
                if name == "branch.oid":
                    head = value
                elif name == "branch.head":
                    branch = value
            elif kind in ("1", "2", "u", "?"):
                # How many fields stand between the kind and the path.
                *fields, path = rest.split(" ", {"1": 7, "2": 8, "u": 9, "?": 0}[kind])
                index, worktree = fields[0] if kind in "12" else kind.upper() * 2
                entries.append({"path": path, "index": index, "worktree": worktree,
                                "orig_path": next(records, None) if kind == "2" else None})
        detached = branch == "(detached)"
        return {"branch": None if detached else branch, "head": None if head == "(initial)" else head,
                "detached": detached, "clean": not entries, "entries": entries,
                "recovery_required": bool(self.ctx.pending_change_ids())}

    def log(self, limit: int = 20, paths: list[str] | None = None, revision: str | None = None,
            include_files: bool = False) -> dict[str, Any]:
        ensure(is_int(limit, 1, 200), "limit must be an integer between 1 and 200")
        selected = _check_paths(paths)
        start = self._head() if revision is None else self._resolve(revision)
        if start is None:
            return {"commits": [], "head": None}
        commits = []
        for record in _fields(self.git.run(["log", f"--max-count={limit}", "-z",
                                            "--format=%H%x1f%an%x1f%ae%x1f%aI%x1f%s", start, "--", *selected]).stdout):
            item: dict[str, Any] = dict(zip(("commit", "author_name", "author_email", "date", "subject"),
                                            record.split("\x1f", 4)))
            if include_files:
                item["files"] = self._commit_files(item["commit"])
            commits.append(item)
        return {"commits": commits, "head": self._head()}

    def _name_status(self, args):
        """``(path, status letter)`` of what a Git command lists with ``--name-status -z``."""
        fields = iter(_fields(self.git.run(args).stdout))
        return ((path, status) for status, path in zip(fields, fields))

    def _commit_files(self, oid: str) -> list[dict[str, str]]:
        return [{"status": status, "path": path} for path, status in self._name_status(
            ["diff-tree", "--root", "--no-commit-id", "--name-status", "-r", "-z", "--no-renames", oid])]

    def diff(self, from_revision: str | None = None, to_revision: str | None = None, staged: bool = False,
             paths: list[str] | None = None, include_untracked: bool = True, max_bytes: int = 262144) -> dict[str, Any]:
        ensure(is_int(max_bytes, 1024, 1 << 23), "max_bytes must be an integer between 1024 and 8388608")
        selected = _check_paths(paths)
        ensure(not (staged and (from_revision or to_revision)), "staged cannot be combined with revisions")
        ensure(to_revision is None or from_revision is not None, "to_revision needs from_revision")
        # An empty repository is compared with the empty tree.
        left = self._resolve(from_revision, "from_revision") if from_revision is not None else (
            self._head() or self.git.text(["hash-object", "-t", "tree", "--stdin"], input=b"").strip())
        right = None if to_revision is None else self._resolve(to_revision, "to_revision")
        options = ["--no-color", "--no-ext-diff", "--no-textconv", "--no-renames"]
        target = [*options, *(["--cached"] if staged else []), left, *([right] if right else []), "--", *selected]
        patch = self.git.run(["diff", *target]).stdout
        status = dict(self._name_status(["diff", "--name-status", "-z", *target]))
        files = []
        for record in _fields(self.git.run(["diff", "--numstat", "-z", *target]).stdout):
            added, deleted, path = record.split("\t", 2)
            files.append({"path": path, "status": status.get(path, "M"), "additions": None if added == "-" else int(added),
                          "deletions": None if deleted == "-" else int(deleted)})
        if include_untracked and not staged and right is None:
            untracked = [item["path"] for item in self.status()["entries"] if item["index"] == "?" and (
                not selected or any(f"{item['path']}/".startswith(f"{chosen}/") for chosen in selected))]
            for path in untracked[:MAX_UNTRACKED_DIFFS]:
                added = self.git.run(["diff", "--no-index", *options, "--", os.devnull, path], ok_codes=(0, 1)).stdout
                patch += added
                files.append({"path": path, "status": "untracked", "additions": sum(
                    line.startswith(b"+") and not line.startswith(b"+++") for line in added.split(b"\n")), "deletions": 0})
        return {"from": left, "to": right or ("index" if staged else "working-tree"),
                "diff": patch[:max_bytes].decode("utf-8", "replace"), "truncated": len(patch) > max_bytes, "files": files}

    def commit(self, message: str, paths: list[str] | None = None, author: dict[str, str] | None = None) -> dict[str, Any]:
        ensure(is_text(message, 20000) and message.strip(),
               "message must be a non-empty string of at most 20000 characters")
        selected = _check_paths(paths)
        env = {}
        if author is not None:
            ensure(isinstance(author, dict) and set(author) == {"name", "email"}
                   and all(isinstance(value, str) and value for value in author.values()),
                   "author must be {\"name\": ..., \"email\": ...}")
            env = {f"GIT_{role}_{key.upper()}": value for role in ("AUTHOR", "COMMITTER") for key, value in author.items()}
        with self.ctx.writing():
            for key in () if author else ("user.name", "user.email"):
                known = self.git.run(["config", "--local", "--get", key], check=False)
                ensure(known.returncode == 0 and known.stdout.strip(),
                       "a commit needs an author: pass author or configure user.name and user.email in the repository",
                       GitError, code="git_identity_required")
            # Without renames both the old and the new name are listed, and judged.
            pending = self.git.run(["-c", "status.renames=false", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                                    "--", *selected]).stdout
            ensure(pending, "the selected paths have no changes to commit", GitError, code="nothing_to_commit",
                   paths=selected)
            require_editable(os.fsdecode(record[3:]) for record in pending.split(b"\0") if record)
            self.git.run(["add", "-A", "--", *selected], env=env)
            self.git.run(["commit", "--no-verify", "--no-gpg-sign", "-q", "-F", "-",
                          *(["--only", "--", *selected] if selected else [])],
                         input=(message.rstrip("\n") + "\n").encode("utf-8"), env=env)
            oid = self._head()
            files = self._commit_files(oid)
            linked = self.changes.link_commit(oid, {
                item["path"]: None if item["status"].startswith("D") else sha256_hex(
                    self.git.run(["cat-file", "blob", f"{oid}:{item['path']}"]).stdout) for item in files})
        return {"commit": oid, "message": message, "files": files, "linked_changes": linked}

    def restore(self, attribution: dict[str, Any], revision: str, paths: list[str],
                expected_sha256: dict[str, str] | None = None, dry_run: bool = False) -> dict[str, Any]:
        """``expected_sha256`` pins what the files must be now."""
        selected = _check_paths(paths)
        ensure(selected, "paths must name at least one file to restore")
        require_editable(selected)
        pinned = expected_sha256 or {}
        ensure(isinstance(pinned, dict) and set(pinned) <= set(selected), "expected_sha256 may only name restored paths")
        oid = ""

        def build(base, catalog):
            nonlocal oid
            oid = self._resolve(revision)
            ops = []
            for path in selected:
                listed = _fields(self.git.run(["ls-tree", "-z", oid, "--", path]).stdout)
                ensure(listed, f"{path} does not exist at revision {oid}", NotFoundError, path=path, revision=oid)
                meta, _, name = listed[0].partition("\t")
                mode, kind, blob = meta.split(" ")
                ensure(name == path and kind == "blob" and mode in ("100644", "100755"),
                       f"{path} is not a regular file at revision {oid}", NotFoundError, path=path, revision=oid, mode=mode)
                current = self.ctx.tree.digest(path) if self.ctx.tree.kind(path) == "file" else None
                expected = pinned.get(path, current and current.sha256)
                ops.append(FileOp(path, "edit" if current or path in pinned else "create",
                                  self.git.run(["cat-file", "blob", blob]).stdout, expected, file_mode(mode == "100755")))
            return ops, {"revision": oid, "paths": selected}, [f"git:{oid}"]

        result = self.authoring._run("restore", attribution, build, dry_run=dry_run)
        return {**result, "revision": oid}
