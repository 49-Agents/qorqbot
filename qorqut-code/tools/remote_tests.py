"""Run ``run_tests.py`` on a separate test machine instead of this one.

A machine opts in with ``~/.config/qorqut-tests/remote.json``::

    {"host": "test-machine.example", "repo": "~/qorqbot-tests/repo", "jobs": 10}

``host`` is anything ``ssh`` accepts; ``repo`` is a clone of this repository on that machine whose test environment was
created once with ``tools/test_env.py create``; ``jobs`` (optional) is the worker count used there unless the call gives
``--jobs``. Without the file nothing changes. ``--local`` or ``QORQUT_TEST_LOCAL=1``
runs here anyway, and a remote that cannot be reached falls back to a local run.

What travels: the commits of this checkout that the remote's ``origin`` does not have (a git bundle of ``HEAD`` against
``origin/dev``), the uncommitted changes (``git diff HEAD --binary``) and the untracked files. The remote checks the same
tree out in a throwaway worktree, runs the same arguments there with ``QORQUT_TEST_LOCAL=1`` and removes the worktree; its
output streams here and its exit code is ours. A ``--changed`` base is resolved to a commit here first, so both machines
select the same files.

Why: a machine that also runs Qorqbot and its agents slows down badly under a full suite on eight workers.
"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONFIG = Path(os.path.expanduser("~/.config/qorqut-tests/remote.json"))
SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30")


def config():
    """The remote settings, or None when this machine runs its tests itself."""
    if os.environ.get("QORQUT_TEST_LOCAL") or not CONFIG.is_file():
        return None
    try:
        settings = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return None
    return settings if isinstance(settings, dict) and settings.get("host") else None


def _git(repo_root, *arguments, **kwargs):
    return subprocess.run(("git", "-C", str(repo_root)) + arguments, check=True, capture_output=True, **kwargs).stdout


def _forwarded(argv, repo_root):
    """The arguments for the remote run: ``--local`` dropped and a ``--changed`` base pinned to a commit."""
    out, index = [], 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--local":
            index += 1
            continue
        if argument == "--changed" or argument.startswith("--changed="):
            if "=" in argument:
                base = argument.split("=", 1)[1]
            elif index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                base = argv[index + 1]
                index += 1
            else:
                base = "origin/dev"
            sha = _git(repo_root, "rev-parse", "--verify", base + "^{commit}", text=True).strip()
            out += ["--changed", sha]
            index += 1
            continue
        out.append(argument)
        index += 1
    return out


def run(argv, repo_root):
    """Run on the configured machine; None when it cannot be used (the caller then runs locally)."""
    settings = config()
    if settings is None:
        return None
    host, repo = settings["host"], settings.get("repo", "~/qorqbot-tests/repo")
    try:
        subprocess.run(SSH + (host, "true"), check=True, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        print("run_tests: test machine %s unreachable; running here" % host, file=sys.stderr)
        return None
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-%d" % os.getpid()
    head = _git(repo_root, "rev-parse", "HEAD", text=True).strip()
    forwarded = _forwarded(argv, repo_root)
    if settings.get("jobs") and not any(a == "--jobs" or a.startswith("--jobs=") for a in forwarded):
        forwarded += ["--jobs", str(int(settings["jobs"]))]   # the test machine's own worker count (config "jobs")
    with tempfile.TemporaryDirectory(prefix="qorqut-remote-tests-") as folder:
        folder = Path(folder)
        bundle = folder / "head.bundle"
        try:
            _git(repo_root, "bundle", "create", str(bundle), "HEAD", "^origin/dev")
        except subprocess.CalledProcessError:
            bundle = None                  # HEAD is already in origin/dev: nothing to send
        (folder / "work.patch").write_bytes(_git(repo_root, "diff", "HEAD", "--binary"))
        untracked = _git(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
        tar = folder / "untracked.tar"
        subprocess.run(("tar", "-C", str(repo_root), "--null", "-T", "-", "-cf", str(tar)), input=untracked, check=True)
        incoming = "~/qorqbot-tests/incoming/" + run_id
        subprocess.run(SSH + (host, "mkdir -p " + incoming), check=True)
        sources = [str(path) for path in (bundle, folder / "work.patch", tar) if path is not None]
        subprocess.run(("scp", "-q", "-o", "BatchMode=yes") + tuple(sources) + ("%s:%s/" % (host, incoming),), check=True)
    worktree = "~/qorqbot-tests/runs/" + run_id
    script = "\n".join((
        "set -e",
        "cd %s && git fetch -q origin" % repo,
        ("git fetch -q %s/head.bundle HEAD" % incoming) if bundle is not None else "true",
        "git worktree add -q --detach %s %s" % (worktree, head),
        "cd %s" % worktree,
        "[ -s %s/work.patch ] && git apply --binary %s/work.patch || true" % (incoming, incoming),
        "tar -xf %s/untracked.tar" % incoming,
        "echo \"run_tests: on $(hostname) at %s\"" % head[:12],
        "set +e",
        "QORQUT_TEST_LOCAL=1 nice -n 5 python3 qorqut-code/tools/run_tests.py %s" % " ".join(shlex.quote(a) for a in forwarded),
        "rc=$?",
        "cd %s && git worktree remove --force %s; rm -rf %s" % (repo, worktree, incoming),
        "exit $rc",
    ))
    completed = subprocess.run(SSH + (host, "bash -s"), input=script.encode())
    return completed.returncode
