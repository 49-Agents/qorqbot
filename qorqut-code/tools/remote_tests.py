"""Run ``run_tests.py`` on the test machine named in CONFIG; uncommitted and untracked work travels along."""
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
    """The settings of the test machine, or None to run here."""
    if not os.environ.get("QORQUT_TEST_LOCAL") and CONFIG.is_file():
        try:
            settings = json.loads(CONFIG.read_text())
        except (OSError, ValueError):
            return None
        if isinstance(settings, dict) and settings.get("host"):
            return settings
    return None


def _git(repo_root, *arguments, **kwargs):
    return subprocess.run(("git", "-C", str(repo_root)) + arguments, check=True, capture_output=True, **kwargs).stdout


def _forwarded(argv, repo_root):
    """Drop ``--local`` and pin a ``--changed`` base to a commit here, so both machines select the same files."""
    out, rest = [], list(argv)
    while rest:
        argument = rest.pop(0)
        name, separator, base = argument.partition("=")
        if name == "--changed":
            if not separator:
                base = rest.pop(0) if rest and not rest[0].startswith("-") else "origin/dev"
            out += [name, _git(repo_root, "rev-parse", "--verify", base + "^{commit}", text=True).strip()]
        elif argument != "--local":
            out.append(argument)
    return out


def run(argv, repo_root):
    """The exit code of the run on the test machine, or None when the caller should run here."""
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
    if settings.get("jobs") and not any(item.partition("=")[0] == "--jobs" for item in forwarded):
        forwarded += ["--jobs", str(int(settings["jobs"]))]
    incoming = "~/qorqbot-tests/incoming/" + run_id
    with tempfile.TemporaryDirectory(prefix="qorqut-remote-tests-") as folder:
        bundle, patch, tar = (Path(folder) / name for name in ("head.bundle", "work.patch", "untracked.tar"))
        try:
            _git(repo_root, "bundle", "create", str(bundle), "HEAD", "^origin/dev")
        except subprocess.CalledProcessError:
            bundle = None  # HEAD is already in origin/dev
        patch.write_bytes(_git(repo_root, "diff", "HEAD", "--binary"))
        untracked = _git(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
        subprocess.run(("tar", "-C", str(repo_root), "--null", "-T", "-", "-cf", str(tar)), input=untracked, check=True)
        subprocess.run(SSH + (host, "mkdir -p " + incoming), check=True)
        sent = tuple(str(path) for path in (bundle, patch, tar) if path)
        subprocess.run(("scp", "-q", "-o", "BatchMode=yes", *sent, "%s:%s/" % (host, incoming)), check=True)
    worktree = "~/qorqbot-tests/runs/" + run_id
    command = " ".join(shlex.quote(item) for item in forwarded)
    script = "\n".join((
        "set -e",
        f"cd {repo} && git fetch -q origin",
        f"git fetch -q {incoming}/head.bundle HEAD" if bundle else "true",
        f"git worktree add -q --detach {worktree} {head}",
        f"cd {worktree}",
        f"[ -s {incoming}/work.patch ] && git apply --binary {incoming}/work.patch || true",
        f"tar -xf {incoming}/untracked.tar",
        f'echo "run_tests: on $(hostname) at {head[:12]}"',
        "set +e",
        f"QORQUT_TEST_LOCAL=1 nice -n 5 python3 qorqut-code/tools/run_tests.py {command}",
        "rc=$?",
        f"cd {repo} && git worktree remove --force {worktree}; rm -rf {incoming}",
        "exit $rc",
    ))
    return subprocess.run(SSH + (host, "bash -s"), input=script.encode()).returncode
