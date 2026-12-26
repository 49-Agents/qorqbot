import os

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from .layout_git import _FILTERS, _index_entries
from .layout_intent import read_held, stamp as _identity
from .support import is_hex

_LIMIT = 96 * 1024 * 1024


def _refuse(condition):
    if condition:
        raise OSError("unsupported or changed Git metadata")


def _read_at(directory, name, limit):
    descriptor, info, raw = read_held(directory, name, "", "", "", limit=limit)
    os.close(descriptor)
    return raw, _identity(info)


def _read(gitfd):
    return [_read_at(gitfd, "HEAD", 4096), _read_at(gitfd, "index", _LIMIT)]


def _check_head(head, run):
    if is_hex(head[:-1].decode("ascii", "replace"), 40) and head.endswith(b"\n"):
        destination = "HEAD"
    else:
        _refuse(not head.startswith(b"ref: refs/heads/") or not head.endswith(b"\n") or head.count(b"\n") != 1)
        destination = os.fsdecode(head[5:-1])
        run(["check-ref-format", destination])
        _refuse(run(["symbolic-ref", "--no-recurse", "HEAD"]) != head[5:])
        _refuse(run(["symbolic-ref", "-q", "--no-recurse", destination], allow_missing=True))
    oid = run(["rev-parse", "--verify", "--end-of-options", destination]).strip()
    _refuse(not is_hex(oid.decode("ascii"), 40) or run(["rev-parse", "--verify", "HEAD"]).strip() != oid)
    _refuse(destination == "HEAD" and head != oid + b"\n")


def _check(rootfd, run):
    gitfd = private_files.open_child_folder(rootfd, ".git")
    try:
        identity = _identity(private_files.stat_folder(gitfd))
        try:
            _read_at(gitfd, "packed-refs", _LIMIT)
        except FileNotFoundError:
            pass
        before = _read(gitfd)
        _index_entries(before[1][0])
        _refuse(run(_FILTERS, allow_missing=True))
        _refuse(run(["rev-parse", "--show-object-format"]).strip() != b"sha1")
        _check_head(before[0][0], run)
        _refuse(_identity(private_files.stat_folder(gitfd)) != identity or _identity(private_files.stat_entry(rootfd, ".git")) != identity
                or _read(gitfd) != before)
    finally:
        gitfd.close()


def check(root, run):
    """The conflicts of a Git state that must be refused before any command inspects the worktree."""
    try:
        rootfd = private_files.open_folder(root)
        try:
            _check(rootfd, run)
        finally:
            rootfd.close()
    except (OSError, UnicodeError, DomainError):
        return [{"code": "git_preflight_failed", "reason": "Unsupported or unsafe Git state"}]
    return []
