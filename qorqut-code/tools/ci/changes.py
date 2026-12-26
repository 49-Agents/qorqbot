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
DOC_FILES = {"README.md", "CONTRIBUTING.md", "RELEASES.md", "SECURITY.md", "LICENSE-SCOPE.md",
             "qorqut-code/README.md", "qorqut-agentic/README.md",
             "qorqut-code/qorqut-operations/README.md", "qorqut-code/qorqut-context/README.md",
             "qorqut-system/README.md", "qorqut-code/tools/distribution/RUNTIME-CONTENTS.md"}
PACKAGING = ("qorqut-code/tools/distribution/", "qorqut-code/tools/export-",
             "qorqut-code/tools/prepare-local.py", "qorqut-code/tools/tests/")
INSTALLATION = ("qorqut-code/app/qorqut/bootstrap/", "qorqut-code/app/qorqut/composition/",
                "qorqut-code/app/qorqut/source_snapshot.py", "qorqut-code/app/qorqut/extensions.py",
                "qorqut-code/qorqut-operations/qorqut_operations/storage/",
                "qorqut-code/qorqut-operations/qorqut_operations/contracts.py")
CONNECTORS = ("extensions/", "services/")
# Extensions built into every download: the distribution check carries their extension folders, with the WhatsApp helper
# built into its folder, each time.
BUNDLED = ("qorqut-code/extensions/treg/", "qorqut-code/extensions/openrouter/",
           "qorqut-code/extensions/whatsapp/", "qorqut-code/extensions/google/",
           "qorqut-code/extensions/slack/", "qorqut-code/extensions/mail/", "qorqut-code/extensions/fastmail/",
           "qorqut-code/extensions/telegram/", "qorqut-code/extensions/imessage/")
BACKEND = ("qorqut-code/app/", "qorqut-code/qorqut-operations/", "qorqut-code/qorqut-context/",
           "qorqut-agentic/", "dependencies/", "qorqut-code/tools/")
# Application code and the example package the dashboard tests load or check, and the runner that runs both.
DASHBOARD_INPUTS = ("qorqut-code/app/qorqut/transport/", "qorqut-code/app/qorqut/service/",
                    "qorqut-code/app/qorqut/browser/", "qorqut-code/app/qorqut/extension_connections.py",
                    "qorqut-code/tools/run_tests.py", "qorqut-code/tools/test_env.py",
                    "qorqut-code/tools/remote_tests.py", "qorqut-agentic/examples/packages/email-composition/")
# The system layer ships in the package and is imported by every first-party package: its tests and the packaging
# checks both depend on it.
LAYER = ("qorqut-system/",)


def select(paths, *, full=False):
    selected = dict.fromkeys(CHECKS, full)
    for path in paths:
        # Documentation directories only: instruction/prompt Markdown is runtime input.
        if path in DOC_FILES or path.startswith(DOCS):
            continue
        if path.startswith((".github/", "qorqut-code/tools/ci/")):
            selected.update(dict.fromkeys(CHECKS, True))
        elif path.startswith(LAYER):
            selected.update(backend=True, distribution=True)
        elif path.startswith(PACKAGING + INSTALLATION):
            selected.update(backend=True, distribution=True, connectors=True)
        elif path.endswith(("pyproject.toml", "requirements.txt", "constraints.txt", ".lock")):
            selected.update(backend=True, distribution=True, connectors=True)
        elif path.startswith(CONNECTORS):
            selected.update(backend=True, distribution=True, connectors=True)
        elif path.startswith(BUNDLED):
            selected.update(backend=True, distribution=True)
            if "/assets/" in path:  # The extension's part of the dashboard, which the dashboard tests load.
                selected["dashboard"] = True
        elif path.startswith("qorqut-code/dashboard/"):
            selected["dashboard"] = True
        elif path.startswith(BACKEND):
            selected["backend"] = True
            if path.startswith(DASHBOARD_INPUTS):
                selected["dashboard"] = True
        else:
            # New/unclassified build inputs must get coverage, not silently skip it.
            selected.update(dict.fromkeys(CHECKS, True))
    return selected


def changed_paths(event, name, head):
    if name == "pull_request":
        base = event["pull_request"]["base"]["sha"]
    elif name == "push":
        base = event["before"]
        if not base.strip("0"):
            return None
    else:
        return None
    # No rename detection: both old and new ownership need checks after a move.
    result = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base, head],
                            capture_output=True, check=True)
    return result.stdout.decode().rstrip("\0").split("\0") if result.stdout else []


def connector_selection(paths, *, full=False):
    """``"all"``/``"none"``: which optional extension bundles this change would qualify. Every extension the app ships is a
    built-in folder now, so no change selects one; only a shared or unclassified build input asks for ``"all"``."""
    if full:
        return "all"
    for path in paths:
        if select([path])["connectors"] and not path.startswith("services/email-engine/"):
            return "all"  # Shared contracts/dependencies/installers affect every connector.
    return "none"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="explicit paths for local inspection")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    paths = args.paths
    full = args.full
    if not paths and os.environ.get("GITHUB_EVENT_PATH"):
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        paths = changed_paths(event, os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_SHA"])
        full = full or paths is None
    result = select(paths or [], full=full)
    result["connector_selection"] = connector_selection(paths or [], full=full)
    print(json.dumps({"paths": paths, "checks": result}, indent=2))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            for name, enabled in result.items():
                stream.write(f"{name}={str(enabled).lower()}\n")


if __name__ == "__main__":
    main()
