#!/usr/bin/env python3
"""Select application checks independently of downloadable installer qualification."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess


CHECKS = ("backend", "dashboard", "distribution", "connectors")
DOCS = ("qorqut-code/docs/", "qorqut-code/dashboard/docs/")
# Documentation only: other Markdown (instructions, prompts) is runtime input.
DOC_FILES = {"README.md", "CONTRIBUTING.md", "RELEASES.md", "SECURITY.md", "LICENSE-SCOPE.md",
             "qorqut-code/README.md", "qorqut-agentic/README.md", "qorqut-code/qorqut-operations/README.md",
             "qorqut-code/qorqut-context/README.md", "qorqut-system/README.md",
             "qorqut-code/tools/distribution/RUNTIME-CONTENTS.md"}
PACKAGING = ("qorqut-code/tools/distribution/", "qorqut-code/tools/export-",
             "qorqut-code/tools/prepare-local.py", "qorqut-code/tools/tests/")
INSTALLATION = ("qorqut-code/app/qorqut/bootstrap/", "qorqut-code/app/qorqut/composition/",
                "qorqut-code/app/qorqut/source_snapshot.py", "qorqut-code/app/qorqut/extensions.py",
                "qorqut-code/qorqut-operations/qorqut_operations/storage/",
                "qorqut-code/qorqut-operations/qorqut_operations/contracts.py")
CONNECTORS = ("extensions/", "services/")
# The extensions built into every download.
BUNDLED = tuple(f"qorqut-code/extensions/{name}/" for name in
                ("treg", "openrouter", "whatsapp", "google", "slack", "mail", "fastmail", "telegram", "imessage"))
BACKEND = ("qorqut-code/app/", "qorqut-code/qorqut-operations/", "qorqut-code/qorqut-context/",
           "qorqut-agentic/", "dependencies/", "qorqut-code/tools/")
DASHBOARD_INPUTS = ("qorqut-code/app/qorqut/transport/", "qorqut-code/app/qorqut/service/",
                    "qorqut-code/app/qorqut/browser/", "qorqut-code/app/qorqut/extension_connections.py",
                    "qorqut-code/tools/run_tests.py", "qorqut-code/tools/test_env.py",
                    "qorqut-code/tools/remote_tests.py", "qorqut-agentic/examples/packages/email-composition/")
LAYER = ("qorqut-system/",)


def _needs(path):
    if path in DOC_FILES or path.startswith(DOCS):
        return ()
    if path.startswith((".github/", "qorqut-code/tools/ci/")):
        return CHECKS
    if path.startswith(LAYER):
        return "backend", "distribution"
    if (path.startswith(PACKAGING + INSTALLATION + CONNECTORS)
            or path.endswith(("pyproject.toml", "requirements.txt", "constraints.txt", ".lock"))):
        return "backend", "distribution", "connectors"
    if path.startswith(BUNDLED):
        # assets/ holds the extension's part of the dashboard.
        return ("backend", "distribution") + (("dashboard",) if "/assets/" in path else ())
    if path.startswith("qorqut-code/dashboard/"):
        return ("dashboard",)
    if path.startswith(BACKEND):
        return ("backend", "dashboard") if path.startswith(DASHBOARD_INPUTS) else ("backend",)
    return CHECKS  # an unclassified input gets coverage rather than being skipped


def select(paths, *, full=False):
    selected = dict.fromkeys(CHECKS, full)
    for path in paths:
        selected.update(dict.fromkeys(_needs(path), True))
    return selected


def changed_paths(event, name, head):
    """None when the event gives no base to compare with, so that everything must run."""
    if name == "pull_request":
        base = event["pull_request"]["base"]["sha"]
    elif name == "push" and event["before"].strip("0"):
        base = event["before"]
    else:
        return None
    # Without rename detection both the old and the new place of a moved file are checked.
    output = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base, head],
                            capture_output=True, check=True).stdout
    return output.decode().rstrip("\0").split("\0") if output else []


def connector_selection(paths, *, full=False):
    hit = full or any(select([path])["connectors"] and not path.startswith("services/email-engine/")
                      for path in paths)
    return "all" if hit else "none"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="explicit paths for local inspection")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    paths, full = args.paths, args.full
    event = os.environ.get("GITHUB_EVENT_PATH")
    if not paths and event:
        paths = changed_paths(json.loads(Path(event).read_text()), os.environ["GITHUB_EVENT_NAME"],
                              os.environ["GITHUB_SHA"])
        full = full or paths is None
    checks = select(paths or [], full=full)
    checks["connector_selection"] = connector_selection(paths or [], full=full)
    print(json.dumps({"paths": paths, "checks": checks}, indent=2))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            stream.writelines(f"{name}={str(value).lower()}\n" for name, value in checks.items())


if __name__ == "__main__":
    main()
