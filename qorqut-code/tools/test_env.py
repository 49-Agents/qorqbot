#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from venv import EnvBuilder

# In CI's install order; the app follows them, with its extra.
LOCAL_PACKAGES = ("qorqut-agentic", "dependencies/document-history", "qorqut-code/qorqut-operations",
                  "qorqut-code/qorqut-context", "qorqut-system", "services/email-engine")
APP_EXTRA = "qorqut-code/app[service]"
LOCKS = (Path("qorqut-code/tools/requirements.txt"), Path("qorqut-code/app/requirements.txt"))
STATE_NAME = "qorqut-test-env.json"


def find_repository(start=None):
    folder = Path(start or Path.cwd()).resolve()
    for place in (folder, *folder.parents):
        if all((place / part).is_dir() for part in ("qorqut-code/app", "qorqut-agentic", "qorqut-system")):
            return place
    raise ValueError(f"{folder} is not inside a Qorqbot checkout")


def source_paths(repo_root):
    """Existing source folders in import order; extension ``code/`` folders are deliberately left out."""
    root = Path(repo_root)
    places = [root / name for name in ("qorqut-system/src", "qorqut-agentic/src", "qorqut-code/qorqut-operations",
                                       "qorqut-code/qorqut-context", "qorqut-code/app",
                                       "dependencies/document-history/src")]
    if (root / "services/email-engine/engine_email").is_dir():
        places.append(root / "services/email-engine")
    return [str(place) for place in places if place.is_dir()]


def default_venv():
    return Path.home() / ".cache" / "qorqut-tests" / "venv"


def venv_python(venv):
    return Path(venv).joinpath(*(("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")))


def locks_digest(paths):
    return hashlib.sha256(b"\0".join(Path(path).read_bytes() for path in paths)).hexdigest()


def create(repo_root, venv=None):
    """True when it installed, False when the virtualenv already records the digest of these locks."""
    root = Path(repo_root)
    venv = default_venv() if venv is None else Path(venv)
    python = venv_python(venv)
    locks = [root / lock for lock in LOCKS]
    for lock in locks:
        if not lock.is_file():
            raise SystemExit(f"the lock {lock} does not exist")
    state, digest = venv / STATE_NAME, locks_digest(locks)
    if python.is_file() and state.is_file():
        try:
            recorded = json.loads(state.read_text())
        except ValueError:
            recorded = None
        if isinstance(recorded, dict) and recorded.get("locks_sha256") == digest:
            print(f"{python} is up to date with the locks of {repo_root}")
            return False
    if not python.is_file():
        EnvBuilder(with_pip=True).create(venv)
    steps = [["--no-deps", "-r", str(lock)] for lock in locks]
    steps.append(["--no-build-isolation", "--no-deps", *(str(root / name) for name in (*LOCAL_PACKAGES, APP_EXTRA))])
    for step in steps:
        code = subprocess.run([str(python), "-m", "pip", "install", *step]).returncode
        if code != 0:
            raise SystemExit(f"pip install {' '.join(step)} failed with exit code {code}")
    state.write_text(json.dumps({"locks_sha256": digest}, indent=2) + "\n")
    print(f"{python} holds the third-party packages of {root}")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="The test environment: one virtualenv of third-party packages and the source path of a checkout.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="create or update the virtualenv with the checkout's dependencies").add_argument(
        "--venv", type=Path, help=f"the virtualenv to make (default: {default_venv()})")
    commands.add_parser("path", help="print the virtualenv's interpreter")
    commands.add_parser("paths", help="print the current repository's source paths, one per line")
    args = parser.parse_args(argv)
    if args.command == "create":
        create(find_repository(), venv=args.venv)
    elif args.command == "paths":
        for place in source_paths(find_repository()):
            print(place)
    else:
        python = venv_python(default_venv())
        if not python.is_file():
            print(f"{python} does not exist: run 'python3 qorqut-code/tools/test_env.py create' first", file=sys.stderr)
            return 1
        print(python)
    return 0


if __name__ == "__main__":
    sys.exit(main())
