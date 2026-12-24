#!/usr/bin/env python3
"""The environment the Qorqut tests run in: one virtualenv of third-party packages for every checkout, and the source
path of a checkout.

    python3 qorqut-code/tools/test_env.py create [--venv PATH]
    python3 qorqut-code/tools/test_env.py path
    python3 qorqut-code/tools/test_env.py paths

CI (``.github/workflows/checks.yml``) installs the first-party packages of the checkout into a fresh virtualenv with
``service-constraints.txt`` and then runs every suite with ``-I``, so no ``PYTHONPATH`` reaches the tests: the installed
copies are the code under test. Locally one virtualenv serves every worktree instead. ``create`` installs the same
packages from one checkout the CI way — the first-party wheels pull their third-party dependencies in, with the
constraints file — and the tests then take the first-party code of whichever checkout runs them from
``source_paths()`` on ``PYTHONPATH``, which comes before the installed copies. The built-in extension packages
(``qorqut_fastmail``, ``qorqut_telegram``, ``qorqut_google``, ``qorqut_treg`` and the other extension folders) are never
installed, here or in CI, and are not on the source path either: a test that imports an extension's package puts that
extension's ``code/`` folder on the path itself, and a test that loads an extension loads it from its own copy.

``create`` is idempotent: the constraints file's digest is recorded in the virtualenv, and a virtualenv that already
holds the recorded digest installs nothing. ``path`` prints the virtualenv's interpreter (run ``create`` first); ``paths``
prints the source paths of the repository that contains the current directory, one per line, in ``PYTHONPATH`` order.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from venv import EnvBuilder

# The first-party distributions CI installs from the checkout, in CI's order; the app last, with its service extra, the
# way CI names it. The app component itself carries no source path of its own: its code is the app distribution.
LOCAL_PACKAGES = ("qorqut-agentic", "dependencies/document-history", "qorqut-code/qorqut-operations",
                  "qorqut-code/qorqut-context", "qorqut-system", "services/email-engine")
APP_EXTRA = "qorqut-code/app[service]"
CONSTRAINTS = Path("qorqut-code") / "app" / "service-constraints.txt"
STATE_NAME = "qorqut-test-env.json"


def find_repository(start=None):
    """The root of the checkout that contains ``start`` (the current directory when not given): the first folder above
    it that holds the app with its layers. ``ValueError`` when no folder above ``start`` is one."""
    folder = Path(start or Path.cwd()).resolve()
    for place in (folder, *folder.parents):
        if all((place / part).is_dir() for part in ("qorqut-code/app", "qorqut-agentic", "qorqut-system")):
            return place
    raise ValueError(f"{folder} is not inside a Qorqbot checkout")


def source_paths(repo_root):
    """The first-party source directories of the checkout at ``repo_root``, in import order: the layers the app builds
    on first, then the app, the document-history layer and the email engine's source (a package in its own folder).
    ``PYTHONPATH`` with these makes every first-party import of a test resolve to this checkout and not to the copy
    installed in the virtualenv. Only folders that exist are listed, so a partial export works as far as it goes.

    The built-in extensions' ``code/`` folders are not listed, as CI's installed environment does not hold them either:
    the extension loader refuses a module that does not come from the code folder it loads, and the tests that load an
    extension put their own copy of that folder on the path. With the repository's folders listed here as well, those
    copies lost to them and every such test failed. A test that imports an extension's package itself adds its folder."""
    root = Path(repo_root)
    places = [
        root / "qorqut-system" / "src",
        root / "qorqut-agentic" / "src",
        root / "qorqut-code" / "qorqut-operations",
        root / "qorqut-code" / "qorqut-context",
        root / "qorqut-code" / "app",
        root / "dependencies" / "document-history" / "src",
    ]
    engine = root / "services" / "email-engine"
    if (engine / "engine_email").is_dir():
        places.append(engine)
    return [str(place) for place in places if place.is_dir()]


def default_venv():
    """The virtualenv every checkout shares: ``~/.cache/qorqut-tests/venv``."""
    return Path.home() / ".cache" / "qorqut-tests" / "venv"


def venv_python(venv):
    """The interpreter of the virtualenv at ``venv``, created or not."""
    if os.name == "nt":
        return Path(venv) / "Scripts" / "python.exe"
    return Path(venv) / "bin" / "python"


def constraints_digest(path):
    """The sha256 of the constraints file at ``path``, the identity ``create`` records in the virtualenv."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _install(python, arguments):
    done = subprocess.run([str(python), "-m", "pip", "install", *arguments])
    if done.returncode != 0:
        raise SystemExit(f"pip install {' '.join(map(str, arguments))} failed with exit code {done.returncode}")


def create(repo_root, venv=None):
    """Create or update the virtualenv at ``venv`` (``default_venv()`` when not given) with the third-party
    dependencies the CI install of the checkout at ``repo_root`` gets. Returns True when it installed, False when the
    virtualenv already held the current constraints digest.

    The two steps are CI's: the build tools and psutil first, then the first-party distributions with the constraints
    file and without build isolation, so their third-party dependencies resolve the constrained way. First-party code
    itself is not taken from the virtualenv: ``source_paths()`` puts the checkout's copies first on ``PYTHONPATH``.
    """
    venv = Path(venv) if venv is not None else default_venv()
    python = venv_python(venv)
    constraints = Path(repo_root) / CONSTRAINTS
    if not constraints.is_file():
        raise SystemExit(f"the constraints file {constraints} does not exist")
    digest = constraints_digest(constraints)
    state = venv / STATE_NAME
    if python.is_file() and state.is_file():
        try:
            recorded = json.loads(state.read_text())
        except ValueError:
            recorded = None
        if isinstance(recorded, dict) and recorded.get("constraints_sha256") == digest:
            print(f"{python} is up to date with {constraints}")
            return False
    if not python.is_file():
        EnvBuilder(with_pip=True).create(venv)
    root = Path(repo_root)
    _install(python, ("setuptools>=77.0.3", "wheel", "psutil>=7,<8"))
    _install(python, ("--no-build-isolation", "-c", str(constraints),
                      *(str(root / name) for name in (*LOCAL_PACKAGES, APP_EXTRA))))
    state.write_text(json.dumps({"constraints_sha256": digest}, indent=2) + "\n")
    print(f"{python} holds the third-party packages of {root} with {constraints}")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="The test environment: one virtualenv of third-party packages and the "
                                                 "source path of a checkout.")
    commands = parser.add_subparsers(dest="command", required=True)
    making = commands.add_parser("create", help="create or update the virtualenv with the checkout's dependencies")
    making.add_argument("--venv", type=Path, default=None,
                        help=f"the virtualenv to make (default: {default_venv()})")
    commands.add_parser("path", help="print the virtualenv's interpreter")
    commands.add_parser("paths", help="print the current repository's source paths, one per line")
    args = parser.parse_args(argv)
    if args.command == "create":
        create(find_repository(), venv=args.venv)
    elif args.command == "path":
        python = venv_python(default_venv())
        if not python.is_file():
            print(f"{python} does not exist: run 'python3 qorqut-code/tools/test_env.py create' first", file=sys.stderr)
            return 1
        print(python)
    else:
        for place in source_paths(find_repository()):
            print(place)
    return 0


if __name__ == "__main__":
    sys.exit(main())
