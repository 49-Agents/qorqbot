"""Verify a prepared installation against its own preparation receipt and write one new verification report.

    python tools/check_installed_host.py --prepared-root PREPARED --output NEW-REPORT.json

``PREPARED`` is the output directory of ``prepare-local.py``. Its ``PREPARATION-RECEIPT.json`` and the ``SOURCE-MANIFEST.json``
of its ``src`` copy are the only truth; nothing is read from sibling checkouts, Git history or an older source receipt. The
checker verifies, and never installs, repairs or modifies anything in the export, the prepared sources, the wheels or the
environments (every interpreter runs ``-I -B``), and contacts no service or provider:

* the manifest components equal the receipt's ``source_components`` and own each wheel's source directory, commit and tree;
* the receipt carries the wheels and environments of the extensions it selected (``paper``, and ``fastmail``, ``openrouter``,
  ``slack`` and ``google`` for a receipt made before they became folders) and none of an extension it did not: a standard
  preparation has the host environment only (with the email engine every installation carries), with no Fastmail package.
  treg, OpenRouter, Slack, WhatsApp, Google and Fastmail are built-in extension folders now, so a preparation carries them in its
  ``src`` copy and no wheel;
* every receipt wheel exists under ``wheels/`` with the recorded SHA-256, name and version;
* in each environment the receipt lists (its owned ``bin/python``), every first-party distribution is one of the receipt's
  wheels, was installed from that exact local wheel file (a missing wheel, another file, a VCS/directory/URL origin or an
  index install is refused), and its installed Python and package resource files equal the wheel's bytes;
* the wheel's top-level packages import from inside the environment, and nothing on ``sys.path`` reaches outside it;
* ``pip check`` passes.

The report lists exactly the environments, wheels and components checked and every failure; the exit status is 1 when it holds
any. It runs no behavioral test: the installed behavior is accepted by the final assembly, not here.
"""

import importlib.util
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

_spec = importlib.util.spec_from_file_location("qorqut_source_snapshot",
                                               Path(__file__).resolve().parents[1] / "qorqut/source_snapshot.py")
_snapshot = importlib.util.module_from_spec(_spec)
# Compiled here, not imported, so no bytecode is written into the checked tree.
exec(compile(Path(_spec.origin).read_bytes(), _spec.origin, "exec"), _snapshot.__dict__)

PROBE = Path(__file__).with_name("installed_host_probe.py")
HEX40 = re.compile(r"[0-9a-f]{40}")
BASE_WHEELS = ("qorqut-agentic", "qorqut-operations", "qorqut-context", "qorqut-system", "document-history", "email-engine",
               "host")
# By selection option; all but "paper" are only found in receipts from before they became built-in folders.
SELECTED_WHEELS = {"paper": ("paper-service", "qorqut-paper"),
                   "fastmail": ("qorqut-fastmail",), "google": ("qorqut-google",),
                   "openrouter": ("qorqut-openrouter",), "slack": ("qorqut-slack",)}
BASE_ENVIRONMENTS = ("venv",)
SELECTED_ENVIRONMENTS = {"paper": "paper-service-venv", "fastmail": "email-engine-venv"}
NOT_CHECKED = ["installed behavior (final assembly's acceptance)", "third-party package contents",
               "services, providers and live data (never contacted)"]


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def digest(content):
    return hashlib.sha256(content).hexdigest()


def inside(path, parent):
    return path == parent or parent in path.parents


@contextmanager
def _scratch():
    with tempfile.TemporaryDirectory(prefix="qorqut-installed-check-") as scratch:
        (Path(scratch) / "home").mkdir()
        yield Path(scratch)


class Verifier:
    def __init__(self, prepared):
        self.prepared, self.failures = prepared, []
        self.receipt, self.components, self.wheels, self.environments = {}, [], {}, {}

    def fail(self, message):
        self.failures.append(message)

    def read_json(self, path, what):
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            self.fail(f"{what} is missing or unreadable ({path}): {error}")
            return None
        if not isinstance(value, dict) or value.get("format") != 1:
            self.fail(f"{what} is not a format 1 record")
            return None
        return value

    def inputs(self):
        receipt = self.read_json(self.prepared / "PREPARATION-RECEIPT.json", "PREPARATION-RECEIPT.json")
        manifest = self.read_json(self.prepared / "src" / "SOURCE-MANIFEST.json", "src/SOURCE-MANIFEST.json")
        if receipt is None or manifest is None:
            return False
        try:
            verified, manifest_digest = _snapshot.validate_export(self.prepared / "src")
            if manifest_digest != receipt.get("source_manifest_sha256") or verified != manifest:
                raise ValueError("source manifest digest differs from preparation")
        except (OSError, ValueError) as exc:
            self.fail(str(exc))
            return False
        self.receipt = receipt
        if receipt.get("state") != "prepared-not-configured":
            self.fail(f"the receipt state is {receipt.get('state')!r}, not 'prepared-not-configured'")
        components = manifest.get("components")
        if not isinstance(components, list) or not components or components != receipt.get("source_components"):
            self.fail("the components of SOURCE-MANIFEST.json differ from the receipt's source_components")
            return False
        for component in components:
            if not (isinstance(component, dict)
                    and all(HEX40.fullmatch(str(component.get(key))) for key in ("commit", "tree"))
                    and all(isinstance(component.get(key), str) for key in ("name", "destination"))):
                self.fail(f"a manifest component lacks a name, destination, 40-hex commit or tree: {component!r}")
                return False
        self.components = components
        return True

    def owner(self, relative):
        owners = [c for c in self.components if (relative + "/").startswith(c["destination"] + "/")]
        return max(owners, key=lambda c: len(c["destination"])) if owners else None

    def _wheel(self, key, entry):
        parts = Path(str(entry.get("file"))).parts
        path = self.prepared.joinpath(*parts)
        if len(parts) != 2 or parts[0] != "wheels" or not parts[1].endswith(".whl") or path.is_symlink() or not path.is_file():
            return f"{entry.get('file')} is missing from wheels/ or is not a plain wheel file"
        data = path.read_bytes()
        if digest(data) != entry.get("sha256"):
            return f"{path.name} has SHA-256 {digest(data)}, the receipt records {entry.get('sha256')}"
        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                metadata = [name for name in names if name.count("/") == 1 and name.endswith(".dist-info/METADATA")]
                if len(metadata) != 1:
                    raise ValueError("it has no single dist-info METADATA")
                header = archive.read(metadata[0]).decode().split("\n\n")[0]
                fields = dict(line.split(": ", 1) for line in header.splitlines()
                              if ": " in line and not line.startswith(" "))
                members = {}
                for name in names:
                    top = name.split("/")[0]
                    if not (name.endswith("/") or top == "__pycache__" or top.endswith((".dist-info", ".data"))):
                        members[name] = digest(archive.read(name))
        except (zipfile.BadZipFile, ValueError, UnicodeDecodeError) as error:
            return f"{path.name} cannot be read: {error}"
        name, version = entry.get("name"), entry.get("version")
        prefix = f"{re.sub('[-_.]+', '_', str(name)).lower()}-{str(version).lower()}-"
        if (fields.get("Name"), fields.get("Version")) != (name, version) or not path.name.lower().startswith(prefix):
            return (f"{path.name} carries {fields.get('Name')} {fields.get('Version')}, the receipt records "
                    f"{name} {version}")
        owner = self.owner(str(entry.get("source")))
        if owner is None or any(owner[own] != entry.get(recorded) for own, recorded in
                                (("name", "component"), ("commit", "commit"), ("tree", "tree"))):
            return f"its source {entry.get('source')} is not owned by the component, commit and tree the receipt records"
        self.wheels[canonical(entry["name"])] = {
            "key": key, "name": entry["name"], "version": entry["version"], "file": path.name, "sha256": entry["sha256"],
            "component": owner["name"], "commit": owner["commit"], "members": members,
            "top_level": sorted({member.split("/")[0].removesuffix(".py") for member in members})}

    def check_wheels(self):
        keys = set()
        for entry in self.receipt.get("wheels", []):
            key = entry.get("key", "?")
            keys.add(key)
            if problem := self._wheel(key, entry):
                self.fail(f"wheel {key}: {problem}")
        selection = self.receipt.get("selection") or {}
        chosen = {key for option, wheels in SELECTED_WHEELS.items() if selection.get(option) for key in wheels}
        other = {key for option, wheels in SELECTED_WHEELS.items() if not selection.get(option) for key in wheels}
        if missing := (set(BASE_WHEELS) | chosen) - keys:
            self.fail(f"the receipt has no wheel for: {', '.join(sorted(missing))}")
        if unselected := other & keys:
            self.fail(f"the receipt carries wheels of extensions it did not select: {', '.join(sorted(unselected))}")

    def check_environments(self):
        recorded = self.receipt.get("environments")
        if not isinstance(recorded, dict):
            self.fail("the receipt records no environments")
            return
        selection = self.receipt.get("selection") or {}
        required = set(BASE_ENVIRONMENTS) | {name for option, name in SELECTED_ENVIRONMENTS.items() if selection.get(option)}
        if missing := required - set(recorded):
            self.fail(f"the receipt records no environment for: {', '.join(sorted(missing))}")
        for option, name in SELECTED_ENVIRONMENTS.items():
            if name in recorded and not selection.get(option):
                self.fail(f"the receipt records {name} without selecting {option.title()}")
        installed_somewhere = set()
        for name, record in sorted(recorded.items()):
            python = self.prepared / name / "bin" / "python"
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or not python.exists():
                self.fail(f"{name}: the environment has no interpreter at {name}/bin/python")
                continue
            expected = {}
            for first_party in record.get("first_party", []):
                wheel = self.wheels.get(canonical(first_party))
                if wheel is None:
                    self.fail(f"{name}: the receipt lists first-party {first_party}, but no verified wheel provides it")
                else:
                    expected[canonical(first_party)] = wheel
            installed_somewhere |= set(expected)
            config = {"environment": str(self.prepared / name), "python": record.get("python"),
                      "wheel_directory": str(self.prepared / "wheels"),
                      "wheels": {key: {k: wheel[k] for k in ("version", "file", "sha256", "members", "top_level")}
                                 for key, wheel in expected.items()}}
            result = self.probe(name, python, config) or {}
            self.environments[name] = {"interpreter": str(python), "python": result.get("python"),
                                       "first_party_checked": sorted(wheel["name"] for wheel in expected.values()),
                                       "distributions": result.get("distributions", {}),
                                       "pip_check": self.pip_check(name, python)}
        for key in sorted(set(self.wheels) - installed_somewhere):
            wheel = self.wheels[key]
            self.fail(f"wheel {wheel['key']} ({wheel['name']}) is not listed as installed in any recorded environment")

    def run_isolated(self, command, scratch):
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(scratch / "home"), "LANG": "C.UTF-8",
                       "PYTHONDONTWRITEBYTECODE": "1", "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                       "PIP_NO_INPUT": "1"}
        return subprocess.run(command, cwd=scratch, env=environment, capture_output=True, text=True, timeout=900)

    def probe(self, name, python, config):
        with _scratch() as scratch:
            file = scratch / "probe-config.json"
            file.write_text(json.dumps(config))
            result = self.run_isolated([str(python), "-I", "-B", str(PROBE), str(file)], scratch)
        try:
            outcome = json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            self.fail(f"{name}: the probe produced no result (exit {result.returncode}): {result.stderr.strip()[-400:]}")
            return None
        self.failures.extend(f"{name}: {message}" for message in outcome["failures"])
        return outcome

    def pip_check(self, name, python):
        with _scratch() as scratch:
            result = self.run_isolated([str(python), "-I", "-B", "-m", "pip", "check"], scratch)
        text = (result.stdout + result.stderr).strip()[-600:]
        if result.returncode:
            self.fail(f"{name}: pip check failed: {text}")
        return {"ok": result.returncode == 0, "output": text}

    def report(self):
        return {"format": 1, "kind": "installed-host-verification",
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "prepared_root": str(self.prepared), "passed": not self.failures,
                "receipt": {key: self.receipt.get(key) for key in ("prepared_at", "python", "selection")},
                "source_components": self.components,
                "wheels": [{k: wheel[k] for k in ("key", "name", "version", "file", "sha256", "component", "commit")}
                           for wheel in self.wheels.values()],
                "environments": self.environments, "failures": self.failures, "not_checked": NOT_CHECKED}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--prepared-root", required=True, type=Path, help="output directory of prepare-local.py")
    parser.add_argument("--output", required=True, type=Path, help="new JSON verification report (must not exist)")
    options = parser.parse_args(argv)
    prepared, output = options.prepared_root.resolve(), Path(os.path.abspath(options.output))

    def refuse(message):
        print(f"check_installed_host: {message}", file=sys.stderr)
        return 2

    if not prepared.is_dir():
        return refuse(f"--prepared-root {prepared} is not a directory")
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        return refuse(f"--output {output} must be a new file in an existing directory")
    output = output.parent.resolve() / output.name
    if inside(output, prepared):
        return refuse("--output must lie outside the prepared root, which is never modified")
    verifier = Verifier(prepared)
    if verifier.inputs():
        verifier.check_wheels()
        verifier.check_environments()
    report = verifier.report()
    with open(output, "x") as handle:
        json.dump(report, handle, indent=2)
        handle.write("\n")
    checked = ", ".join(f"{name} ({len(value['first_party_checked'])} first-party)"
                        for name, value in report["environments"].items())
    print(f"environments checked: {checked or 'none'}\nreport: {output}")
    if report["failures"]:
        print(f"FAILED ({len(report['failures'])}):\n  " + "\n  ".join(report["failures"]), file=sys.stderr)
        return 1
    print("passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
