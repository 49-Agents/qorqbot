"""Offline readiness and opt-in staging for the Outlook bridge's pinned browser client.

The bridge loads ``playwright-core`` from beside ``outlook_bridge.mjs``. A release that
lacks it cannot reach Outlook at all, and that used to surface as a generic
``outlook_bridge_unavailable``. This module gives the operator two explicit commands:

    python -m engine_email.outlook_dependencies check [--bridge PATH] [--node NODE] [--require]
    python -m engine_email.outlook_dependencies stage --source DIR --stage NEW_DIR [...]

``check`` runs the installed bridge with ``--check-dependencies``, so resolution happens at
exactly the location the service would use, with the configured Node. It reads no
configuration file, opens no browser and contacts no provider or network endpoint.
When Outlook is not configured (``EMAIL_OUTLOOK_WEB_FILE`` unset) a Fastmail-only
installation is simply "not required"; when it is configured, a failed check exits
non-zero and no other sender or provider is ever substituted.

``stage`` is never run by the service or by tests that touch a release. It prepares the
pinned dependency tree in a NEW directory and refuses any existing artifact. It never
touches ``/opt``, never installs a browser and never starts a service.

Output is one JSON line of stable codes. Exception text, paths and process output are
never copied into it.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

STAGED_FILES = ("outlook_bridge.mjs", "outlook_capture.mjs", "outlook_quota.mjs", "package.json", "package-lock.json")
CHECK_FLAG = "--check-dependencies"
NPM_ARGS = ("ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund")
PROTECTED_ROOTS = (Path("/opt"),)
READY, NOT_READY, REFUSED = 0, 2, 64


def packaged_bridge():
    return Path(__file__).with_name("outlook_bridge.mjs")


def outlook_configured(environ=None):
    return bool((os.environ if environ is None else environ).get("EMAIL_OUTLOOK_WEB_FILE"))


def _output(command, environ):
    """What the command prints, or None when it cannot run."""
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=False, env=environ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def check_dependencies(bridge=None, node=None, *, environ=None):
    """{"ready", "code", ...}; an installation that is not ready is an answer, never an exception."""
    environ = dict(os.environ if environ is None else environ)
    bridge = packaged_bridge() if bridge is None else Path(bridge)
    node = node or shutil.which("node", path=environ.get("PATH"))
    if node is None:
        return {"ready": False, "code": "outlook_node_missing"}
    version = re.fullmatch(r"v(\d+)\.\d+\.\d+", (_output([node, "--version"], environ) or b"").decode("ascii", "replace").strip())
    if version is None:
        return {"ready": False, "code": "outlook_node_unusable"}

    def answer(code, **found):
        return {"ready": code == "ready", "code": code, "node": version[0], **found}

    if int(version[1]) < 20:
        return answer("outlook_node_unsupported")
    try:
        text = bridge.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return answer("outlook_bridge_missing")
    if CHECK_FLAG not in text:  # An older bridge would wait for a request instead.
        return answer("outlook_readiness_unsupported")
    printed = _output([node, str(bridge), CHECK_FLAG], environ)
    if printed is None:
        return answer("outlook_bridge_unavailable")
    try:
        response = json.loads(printed)
    except ValueError:
        response = None
    if isinstance(response, dict) and response.get("ok") is not True:
        code = response.get("error")
        known = isinstance(code, str) and re.fullmatch("outlook_[a-z_]{1,80}", code)
        return answer(code if known else "outlook_bridge_failed")
    result = response.get("result") if isinstance(response, dict) else None
    found = result.get("version") if isinstance(result, dict) and result.get("dependency") == "playwright-core" else None
    if not isinstance(found, str) or not re.fullmatch(r"\d+\.\d+\.\d+", found):
        return answer("outlook_bridge_response_invalid")
    return answer("ready", playwright_core=found)


def _protected(path):
    return any(path.resolve().is_relative_to(root.resolve()) for root in PROTECTED_ROOTS)


def stage_problem(source, stage):
    """The code of the reason not to stage into this directory, or None; only looks at paths."""
    if stage.is_symlink():
        return "stage_target_is_symlink"
    if _protected(stage):
        return "stage_target_protected"
    origin, target = source.resolve(), stage.resolve()
    if target.is_relative_to(origin) or origin.is_relative_to(target):
        return "stage_target_overlaps_source"
    if stage.exists() and (not stage.is_dir() or any(stage.iterdir())):
        return "stage_target_exists"
    return None


def source_problem(source):
    if _protected(source):
        return "stage_source_protected"
    return None if all((source / name).is_file() for name in STAGED_FILES) else "stage_source_incomplete"


def _check(args):
    if not args.require and not outlook_configured():
        return READY, {"required": False, "ready": None, "code": "outlook_not_configured"}
    outcome = check_dependencies(args.bridge, args.node)
    return READY if outcome["ready"] else NOT_READY, {"required": True, **outcome}


def _stage(args):
    source, stage = args.source, args.stage
    npm, node = args.npm or shutil.which("npm"), args.node or shutil.which("node")
    problem = source_problem(source) or stage_problem(source, stage) or (None if npm and node else "outlook_node_missing")
    if problem:
        return REFUSED, {"staged": False, "ready": False, "code": problem}
    if args.dry_run:
        return READY, {"staged": False, "ready": None, "code": "dry_run", "would_run": " ".join(("npm", *NPM_ARGS))}
    stage.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = stage / "engine_email"
    target.mkdir(mode=0o700)
    for name in STAGED_FILES:
        shutil.copy2(source / name, target / name)
    # npm's launcher looks for node on PATH: it has to find the chosen one.
    path = os.pathsep.join([str(Path(node).resolve().parent), os.environ.get("PATH", "")])
    try:
        installed = subprocess.run([npm, *NPM_ARGS, *(["--offline"] if args.offline else [])], cwd=target,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=False,
            env={**os.environ, "PATH": path, "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1"}).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        installed = False
    if not installed:
        return NOT_READY, {"staged": True, "installed": False, "ready": False, "code": "outlook_dependency_install_failed"}
    outcome = check_dependencies(target / "outlook_bridge.mjs", node)
    return READY if outcome["ready"] else NOT_READY, {"staged": True, "installed": True, **outcome}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m engine_email.outlook_dependencies",
        description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="offline readiness of the installed bridge")
    check.set_defaults(run=_check)
    check.add_argument("--bridge", type=Path, help="installed outlook_bridge.mjs (default: the packaged one)")
    check.add_argument("--node", help="Node executable (default: node on PATH, as the service launches it)")
    check.add_argument("--require", action="store_true", help="fail when not ready even if EMAIL_OUTLOOK_WEB_FILE is unset")
    stage = commands.add_parser("stage", help="opt-in: prepare pinned npm dependencies in a NEW directory")
    stage.set_defaults(run=_stage)
    stage.add_argument("--source", type=Path, required=True, help="engine_email directory to stage from")
    stage.add_argument("--stage", type=Path, required=True, help="new empty directory; never an existing artifact")
    stage.add_argument("--node", help="Node executable to use for npm and the readiness check")
    stage.add_argument("--npm", help="npm executable (default: npm on PATH)")
    stage.add_argument("--offline", action="store_true", help="install from the local npm cache only")
    stage.add_argument("--dry-run", action="store_true", help="validate the target and print the plan only")
    args = parser.parse_args(argv)
    status, report = args.run(args)
    print(json.dumps(report, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
