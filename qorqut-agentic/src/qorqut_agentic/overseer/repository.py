"""The questions about Git that the application of a change asks."""
import os
from pathlib import Path

from ..history import GitRunner
from .records import must


def git_for(ctx, root=None, state=None):
    """Git on the folder of a layer, by default the active one of ``ctx``."""
    return GitRunner(ctx.git_executable, root or ctx.root, Path(state or ctx.store.state_dir) / "scratch" / "git-home")


def commit_of(git, name="HEAD^{commit}"):
    return git.text(["rev-parse", "--verify", name]).strip()


def ref_commit(git, ref):
    """The object a ref names, or an empty string."""
    return git.text(["rev-parse", "--verify", "--quiet", ref], check=False).strip()


def is_dirty(git):
    return bool(git.run(["status", "--porcelain=v1", "-z", "--untracked-files=all"]).stdout)


def is_at(git, commit):
    return commit_of(git) == commit and not is_dirty(git)


def descends(git, ancestor, commit):
    return git.run(["merge-base", "--is-ancestor", ancestor, commit], check=False).returncode == 0


def is_candidate(git, delta_id, candidate, base, tree):
    """Whether a commit still is the one that ``prepare_merge`` makes of a tree."""
    return (is_built_on(git, candidate, base, tree)
            and f"Delta-ID: {delta_id}" in git.text(["log", "-1", "--format=%B", candidate]))


def is_built_on(git, candidate, base, tree):
    return (git.text(["rev-parse", candidate + "^{tree}"]).strip() == tree
            and git.text(["rev-list", "--parents", "-n", "1", candidate]).split() == [candidate, base])


def committed(git, revision, path, code, message, /, **details):
    """The bytes of a file in a commit, ``None`` where there is none; refused for anything but a regular file."""
    record = git.run(["ls-tree", "-z", revision, "--", path]).stdout
    if not record:
        return None
    meta, _, name = record.rstrip(b"\0").partition(b"\t")
    mode, kind, oid = meta.decode().split(" ")
    must(name.decode() == path and kind == "blob" and mode in ("100644", "100755"), code, message, **details)
    return git.run(["cat-file", "blob", oid]).stdout


def changed_paths(git, base, tree):
    """The changed paths with their status letters A, M or D."""
    fields = git.run(["diff-tree", "--no-commit-id", "--name-status", "-r", "-z", "--no-renames", base, tree]).stdout.decode(
        "utf-8", "strict").split("\0")
    return dict(zip(fields[1::2], fields[::2]))


def is_real(*paths):
    """Whether no path goes through a link."""
    return all(Path(os.path.realpath(path)) == path for path in paths)
