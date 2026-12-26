from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import private_files

BRANCH = "qorqut-instance"  # neither publisher's history branch
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
IDENTITY = ("Qorqut", "qorqut@localhost")  # as the table publisher
MESSAGE = "Initialize the Qorqut instance repository\n\nEmpty bootstrap commit: no instance content is recorded.\n"
TIMEOUT = 30
OBJECT_ID = re.compile(r"[0-9a-f]{40}")
LOCAL_ONLY = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
              "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false", "-c", "protocol.allow=never")


@dataclass(frozen=True)
class HistoryRepository:
    """``created`` False: ``.git`` existed, and nothing was read or changed."""
    path: Path
    created: bool
    branch: str | None = None
    commit: str | None = None


def _refuse(message: str) -> DomainError:
    return DomainError("invalid_configuration", message)


def operations_root(value) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise _refuse("The operations root must be a path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path) or path == Path(path.anchor):
        raise _refuse("The operations root must be an absolute path without traversal, and not the filesystem root")
    if os.path.realpath(path) != str(path):
        raise _refuse("The operations root and its ancestors must not be symlinks")
    try:
        info = private_files.stat_folder(path)
    except OSError as exc:
        raise _refuse("The operations root is missing") from exc
    if not stat.S_ISDIR(info.st_mode) or not private_files.is_private_and_mine(info):
        raise _refuse("The operations root must be a directory owned by the service user with mode 0700")
    return path


def _failed(message: str, **details) -> DomainError:
    return DomainError("history_repository_failed", message, details=details or None)


class _Git:
    def __init__(self, root: Path, runner, date: str):
        self.root, self.runner, self.date = root, runner, date
        self.git_dir = root / ".git"

    def __call__(self, *arguments, data=b"", repository=True) -> str:
        env = {key: os.environ[key] for key in ("PATH", "TMPDIR") if key in os.environ}
        env.update(LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, XDG_CONFIG_HOME=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
                   GIT_CEILING_DIRECTORIES=str(self.root.parent))
        for role in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{role}_NAME": IDENTITY[0], f"GIT_{role}_EMAIL": IDENTITY[1],
                        f"GIT_{role}_DATE": self.date})
        if repository:
            env["GIT_DIR"] = str(self.git_dir)
        try:
            result = self.runner(["git", *LOCAL_ONLY, *arguments], input=data, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env, cwd=str(self.root), timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise _failed("Git did not complete the history repository setup", command=arguments[0]) from exc
        if result.returncode != 0:
            raise _failed("Git failed the history repository setup", command=arguments[0],
                          returncode=result.returncode)
        return result.stdout.decode("utf-8", "replace").strip()

    def oid(self, *arguments, **options) -> str:
        value = self(*arguments, **options)
        if not OBJECT_ID.fullmatch(value):
            raise _failed("Git returned an invalid object identity", command=arguments[0])
        return value


def provision_history_repository(operations, *, runner=None, created_at=None) -> HistoryRepository:
    """``runner`` stands in for ``subprocess.run``; ``created_at`` is the commit date as a UTC ISO timestamp.

    A failure after ``git init`` raises and leaves what exists."""
    root = operations_root(operations)
    if os.path.lexists(root / ".git"):
        return HistoryRepository(root, created=False)
    git = _Git(root, runner or subprocess.run, created_at or utc_now())
    with private_files.private_umask():
        git("init", "--quiet", "--template=", "--object-format=sha1", f"--initial-branch={BRANCH}", str(root),
            repository=False)
        if git.oid("mktree", data=b"") != EMPTY_TREE:
            raise _failed("The bootstrap tree is not Git's empty tree")
        commit = git.oid("commit-tree", EMPTY_TREE, "-m", MESSAGE)
        git("update-ref", f"refs/heads/{BRANCH}", commit, "0" * len(commit))
        _verify(git, commit)
    return HistoryRepository(root, created=True, branch=BRANCH, commit=commit)


def _require(condition, message):
    if not condition:
        raise _failed(message)


def _verify(git: _Git, commit: str) -> None:
    ref = f"refs/heads/{BRANCH}"
    toplevel = git("rev-parse", "--show-toplevel", "--absolute-git-dir", repository=False).split("\n")
    _require(toplevel == [str(git.root), str(git.git_dir)],
             "The new repository is not the operations root's own repository")
    _require(git("symbolic-ref", "HEAD") == ref and git("for-each-ref", "--format=%(refname)") == ref,
             "The new repository does not have exactly the neutral branch checked out")
    _require(git.oid("rev-parse", "--verify", "HEAD^{commit}") == commit
             and git.oid("rev-parse", "HEAD^{tree}") == EMPTY_TREE, "HEAD is not the empty bootstrap commit")
    _require(git("rev-list", "--parents", "HEAD") == commit and git("ls-tree", "-r", "HEAD") == "",
             "The bootstrap history is not a single parentless empty commit")
    _require("gpgsig" not in git("cat-file", "commit", commit), "The bootstrap commit must not be signed")
    keys = git("config", "--local", "--list", "--name-only").split("\n")
    _require(not any(key.startswith(("remote.", "include", "branch.", "user.", "core.worktree")) for key in keys),
             "The new repository has unexpected local configuration")
    _require(not os.path.lexists(git.git_dir / "index") and not os.path.lexists(git.git_dir / "hooks"),
             "The new repository has an index or hooks")
    for path in (git.git_dir, *git.git_dir.rglob("*")):
        _require(path.is_symlink() or private_files.is_private(private_files.stat_folder(path)),
                 "The new repository is not owner-private")
