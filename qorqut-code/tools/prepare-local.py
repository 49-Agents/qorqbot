#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
from datetime import datetime, timezone
from email.parser import Parser
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from urllib.parse import unquote, urlparse
import zipfile

try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    try:
        from pip._vendor.packaging.requirements import Requirement
        from pip._vendor.packaging.utils import canonicalize_name
    except ImportError:
        Requirement = canonicalize_name = None

_SNAPSHOT = Path(__file__).resolve().parents[1] / "app/qorqut/source_snapshot.py"
_snapshot = importlib.util.module_from_spec(importlib.util.spec_from_file_location("qorqut_source_snapshot", _SNAPSHOT))
exec(compile(_SNAPSHOT.read_bytes(), str(_SNAPSHOT), "exec"), _snapshot.__dict__)

# (receipt key, folder in the export) of the wheels.
ENGINES = [("qorqut-agentic", "qorqut-agentic"), ("qorqut-operations", "qorqut-code/qorqut-operations"),
           ("qorqut-context", "qorqut-code/qorqut-context"), ("qorqut-system", "qorqut-system"),
           ("document-history", "dependencies/document-history")]
HOST = ("host", "qorqut-code/app")
EMAIL_ENGINE = ("email-engine", "services/email-engine")
PAPER_SERVICE = ("paper-service", "services/paper-service")
PAPER_BRIDGE = ("qorqut-paper", "extensions/qorqut-paper")

WHATSAPP_FOLDER = "qorqut-code/extensions/whatsapp"
WHATSAPP_CODE = WHATSAPP_FOLDER + "/code"
WHATSAPP_WHEEL = "qorqut-whatsapp"
# What the helper build adds to its wheel (a trailing slash: a folder); only these members are taken.
WHATSAPP_BUILT = ("qorqut_whatsapp/bin/whatsapp-personal", "qorqut_whatsapp/build.json", "qorqut_whatsapp/third_party/")
WHATSAPP_HELPER = "qorqut_whatsapp/bin/whatsapp-personal"

REQUIRED = [
    "qorqut-agentic/pyproject.toml", "qorqut-system/pyproject.toml", "qorqut-code/app/pyproject.toml",
    "qorqut-code/app/requirements.txt", "qorqut-code/app/package-sources.json",
    "qorqut-code/qorqut-operations/pyproject.toml", "qorqut-code/qorqut-context/pyproject.toml",
    "qorqut-code/dashboard/index.html",
    "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles",
    "dependencies/document-history/pyproject.toml",
    "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/email/plugin.yaml",
    "services/email-engine/pyproject.toml"]
REQUIRED_PAPER = ["extensions/qorqut-paper/pyproject.toml", "services/paper-service/pyproject.toml",
                  "services/paper-service/requirements/runtime.lock"]
REQUIRED_WHATSAPP = [WHATSAPP_CODE + "/pyproject.toml"]

NOT_INCLUDED = ["owner identity and installation configuration", "operating-system services", "native coding CLIs",
                "browser runtime (npm)", "WhatsApp tool (Go build)", "Paper web UI artifact (npm build)",
                "any started process or provider contact"]

# Run by each environment's interpreter.
INVENTORY = """
import importlib.metadata, json, sys
rows = []
for dist in importlib.metadata.distributions():
    name = dist.metadata["Name"]
    if name:
        direct = dist.read_text("direct_url.json")
        rows.append([name, dist.version, json.loads(direct).get("url") if direct else None])
rows.sort(key=lambda row: row[0].lower())
print(json.dumps({"python": sys.version.split()[0], "distributions": rows}))
"""

FIRST_PARTY = re.compile(r"qorqut-")
TOOLS_LOCK = Path(__file__).with_name("requirements.txt")
HOST_EXTRAS = ("service",)
# The only ambient pip settings kept.
PIP_KEEP = {"PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CERT", "PIP_CLIENT_CERT", "PIP_PROXY",
            "PIP_CACHE_DIR", "PIP_NO_CACHE_DIR", "PIP_TIMEOUT", "PIP_RETRIES"}


class PrepareError(Exception):
    pass


def inside(path, parent):
    return path == parent or parent in path.parents


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _verified(root):
    """(components, manifest digest) of a valid export."""
    try:
        manifest, digest = _snapshot.validate_export(root)
    except (OSError, ValueError) as exc:
        raise PrepareError(str(exc)) from exc
    return manifest["components"], digest


def _metadata(archive, member):
    return Parser().parsestr(archive.read(member).decode())


def _is_built(name, built):
    return name == built or built.endswith("/") and name.startswith(built)


class Preparer:
    def __init__(self, source, output, paper, wheel_cache=None, whatsapp=None):
        self.source, self.output, self.paper = source, output, paper
        self.wheel_cache, self.whatsapp = wheel_cache, whatsapp
        self.src, self.wheels, self.logs, self.work = (output / name for name in ("src", "wheels", "logs", "build"))
        self.tmp = self.work / "tmp"
        self.wheel_inputs, self.reused, self.built, self.meta = {}, set(), {}, {}
        self.build_python, self.step = None, 0
        dropped = {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        self.env = {key: value for key, value in os.environ.items()
                    if key not in dropped and not key.startswith("GIT_")
                    and (not key.startswith("PIP_") or key in PIP_KEEP)}
        self.env.update(PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
                        PIP_NO_INPUT="1", TMPDIR=str(self.tmp))

    def check_links(self):
        """Refuse a link that is absolute or leads out of the export; linked folders are not entered."""
        bad = [path.relative_to(self.source).as_posix()
               for directory, names, files in os.walk(self.source)
               for path in (Path(directory, entry) for entry in (*names, *files))
               if path.is_symlink() and (os.path.isabs(os.readlink(path))
                                         or not inside(Path(os.path.realpath(path)), self.source))]
        if bad:
            more = f" (and {len(bad) - 5} more)" if len(bad) > 5 else ""
            raise PrepareError("the source export contains symlinks that are absolute or resolve outside it: "
                               + ", ".join(bad[:5]) + more)

    def check_source(self):
        self.check_links()
        required = [*REQUIRED, *(REQUIRED_PAPER if self.paper else ()),
                    *(REQUIRED_WHATSAPP if self.whatsapp else ())]
        missing = [name for name in required if not (self.source / name).exists()]
        if missing:
            empty = [name for name in ("qorqut-operations", "qorqut-context", "dashboard")
                     if (folder := self.source / "qorqut-code" / name).is_dir() and not any(folder.iterdir())]
            hint = f"; empty gitlink locations that need their own source component: {', '.join(empty)}" if empty else ""
            raise PrepareError("the source export is incomplete, missing: " + ", ".join(missing) + hint)
        self.components, self.manifest_digest = _verified(self.source)
        for _, relative in self.wheel_sources():
            if (self.source / relative / ".git").exists():
                raise PrepareError(f"{relative} is a Git checkout, not an export; use export-unified.py")

    def wheel_sources(self):
        return [*ENGINES, EMAIL_ENGINE, HOST, *((PAPER_SERVICE, PAPER_BRIDGE) if self.paper else ())]

    def run(self, name, command):
        self.step += 1
        log = self.logs / f"{self.step:02d}-{name}.log"
        print(f"==> {name}", flush=True)
        with open(log, "wb") as handle:
            code = subprocess.run([str(part) for part in command], cwd=self.work, env=self.env, stdout=handle,
                                  stderr=subprocess.STDOUT).returncode
        if code:
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-15:])
            raise PrepareError(f"{name} failed (exit {code}); full log: {log}\n{tail}")

    def check_lock(self, path):
        for line in path.read_text().splitlines():
            found = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if found and FIRST_PARTY.match(canonicalize_name(found[1])):
                raise PrepareError(f"paper-service-venv: {path.name} lists the first-party package {found[1]}")

    def make_environment(self, directory):
        self.run(f"create {directory.name}", [sys.executable, "-m", "venv", directory])
        return directory / "bin" / "python"

    def build(self, key, relative):
        # Keyed by content, not commit or time: an unrelated commit must not rebuild the wheel.
        inputs = {"source": _snapshot.snapshot_sha256(self.src / relative), "python": sys.version,
                  "platform": sysconfig.get_platform(), "builder": _sha256(Path(__file__)),
                  "tools": _sha256(TOOLS_LOCK), "snapshot": _sha256(_SNAPSHOT)}
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        self.wheel_inputs[key] = fingerprint
        if cached := self.cached_wheel(fingerprint):
            print(f"==> reuse wheel {key}", flush=True)
            wheel = self.wheels / cached.name
            shutil.copy2(cached, wheel)
            self.reused.add(key)
        else:
            wheel = self.build_wheel(key, relative)
            self.cache_wheel(fingerprint, wheel)
        self.built[key] = wheel
        with zipfile.ZipFile(wheel) as archive:
            member = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
            self.meta[key] = _metadata(archive, member)
        return wheel

    def adopt_whatsapp_helper(self):
        if not self.whatsapp.is_file() or self.whatsapp.is_symlink() or self.whatsapp.suffix != ".whl":
            raise PrepareError(f"--with-whatsapp is not a wheel file: {self.whatsapp}")
        root = self.src / WHATSAPP_CODE
        package = root / WHATSAPP_HELPER.split("/")[0]
        if package.is_symlink() or not package.is_dir():
            raise PrepareError(f"the export has no {WHATSAPP_CODE}/{package.name} folder")
        taken = []
        with zipfile.ZipFile(self.whatsapp) as archive:
            names = archive.namelist()
            for name, count in Counter(names).items():
                if count > 1:
                    raise PrepareError(f"the WhatsApp wheel holds {name} more than once")
            for name in names:
                if name.endswith("/") or name.split("/", 1)[0].endswith(".dist-info"):
                    continue
                if not any(_is_built(name, built) for built in WHATSAPP_BUILT):
                    # Everything else must be the export's own code, byte for byte.
                    path = root / name
                    if (".." in Path(name).parts or path.is_symlink() or not path.is_file()
                            or path.read_bytes() != archive.read(name)):
                        raise PrepareError(f"the WhatsApp wheel file {name} is not the export's {WHATSAPP_CODE}/{name}")
                    continue
                info = archive.getinfo(name)
                if ("\\" in name or any(part in ("", "..") for part in name.split("/"))
                        or any(ord(character) < 32 for character in name)):
                    raise PrepareError(
                        f"the WhatsApp wheel file {name} is not a name inside {WHATSAPP_CODE}/{package.name}")
                kind = stat.S_IFMT(info.external_attr >> 16)
                if kind and kind != stat.S_IFREG:
                    raise PrepareError(f"the WhatsApp wheel file {name} is a link or another special file")
                if info.file_size > _snapshot.MAX_FILE:
                    raise PrepareError(f"the WhatsApp wheel file {name} is larger than the source snapshot allows")
                taken.append(info)
            missing = [built for built in WHATSAPP_BUILT if not any(_is_built(name, built) for name in names)]
            if missing:
                raise PrepareError("the WhatsApp wheel lacks its built " + ", ".join(missing))
            member = next((name for name in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", name)), None)
            if member is None:
                raise PrepareError("the WhatsApp wheel has no distribution METADATA")
            metadata = _metadata(archive, member)
            project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
            if (metadata["Name"] != project["name"] or metadata["Version"] != project["version"]
                    or project["name"] != WHATSAPP_WHEEL):
                raise PrepareError("the WhatsApp wheel is not qorqut-whatsapp at the export's version")
            for info in taken:  # every refusal comes before the first write
                if os.path.lexists(root / info.filename):
                    raise PrepareError(f"the export already holds {WHATSAPP_CODE}/{info.filename}")
                folder = package
                for part in PurePosixPath(info.filename).parts[1:-1]:
                    folder = folder / part
                    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                        raise PrepareError(
                            f"{WHATSAPP_CODE}/{folder.relative_to(root).as_posix()} is a link or not a folder")
            for info in taken:
                target = root / info.filename
                helper = info.filename == WHATSAPP_HELPER
                target.parent.mkdir(parents=True, exist_ok=True)
                # Exclusive creation; the process's own mask applies to the mode.
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                                     0o755 if helper else 0o644)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(archive.read(info))
                if helper and not os.access(target, os.X_OK):
                    raise PrepareError(
                        f"the WhatsApp helper in {WHATSAPP_CODE} is not executable; check this process's umask")
        self.seal_source()

    def seal_source(self):
        """Update the copy's manifest digest for the component that gained files, so that the copy still verifies."""
        manifest_file = self.src / "SOURCE-MANIFEST.json"
        manifest = _snapshot.validate_manifest(
            json.loads(manifest_file.read_text(), object_pairs_hook=_snapshot.unique_object))
        owner = self.owner(WHATSAPP_FOLDER)["name"]
        for component in manifest["components"]:
            if component["name"] == owner:
                component["snapshot_sha256"] = _snapshot.component_digest(self.src, component, manifest["components"])
        manifest_file.write_bytes(_snapshot.canonical(manifest) + b"\n")
        self.components, self.manifest_digest = _verified(self.src)

    def cached_wheel(self, fingerprint):
        if self.wheel_cache is None:
            return None
        entry = self.wheel_cache / fingerprint
        try:
            record = json.loads((entry / "wheel.json").read_text())
            name = record["file"]
            wheel = entry / name
            if (record["inputs"] == fingerprint and Path(name).name == name and name.endswith("-py3-none-any.whl")
                    and not wheel.is_symlink() and _sha256(wheel) == record["sha256"]):
                with zipfile.ZipFile(wheel) as archive:
                    if archive.testzip() is None:
                        return wheel
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            pass  # a missing, partial or corrupt entry is a miss
        return None

    def cache_wheel(self, fingerprint, wheel):
        if self.wheel_cache is None or not wheel.name.endswith("-py3-none-any.whl"):
            return
        # An entry appears whole or not at all; a cache that cannot be written does not stop the preparation.
        with contextlib.suppress(OSError):
            self.wheel_cache.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".partial-", dir=self.wheel_cache) as folder:
                stage = Path(folder) / "entry"
                stage.mkdir()
                shutil.copy2(wheel, stage / wheel.name)
                record = {"inputs": fingerprint, "file": wheel.name, "sha256": _sha256(wheel)}
                (stage / "wheel.json").write_text(json.dumps(record) + "\n")
                stage.rename(self.wheel_cache / fingerprint)

    def build_wheel(self, key, relative):
        if self.build_python is None:  # made only when some wheel is not cached
            python = self.make_environment(self.work / "build-venv")
            self.run("install build tools", [python, "-m", "pip", "install", "-r", TOOLS_LOCK])
            self.build_python = python
        source = self.work / "sources" / key
        shutil.copytree(self.src / relative, source, symlinks=True)
        before = set(self.wheels.iterdir())
        self.run(f"build wheel {key}", [self.build_python, "-m", "pip", "wheel", "--no-build-isolation", "--no-deps",
                                         "--wheel-dir", self.wheels, source])
        new = [path for path in set(self.wheels.iterdir()) - before if path.suffix == ".whl"]
        if len(new) != 1:
            raise PrepareError(f"building {relative} produced {len(new)} wheels; expected exactly one")
        return new[0]

    def plan_first_party(self):
        self.local = {}  # normalized distribution name: build key
        for key, message in self.meta.items():
            name = canonicalize_name(message["Name"])
            if name in self.local:
                raise PrepareError(f"two selected sources build the first-party distribution {name}: "
                                   f"{self.local[name]} and {key}")
            self.local[name] = key

    def check_first_party(self, environment, keys, extras=None):
        members = {canonicalize_name(self.meta[key]["Name"]): key for key in keys}
        active = {key: set((extras or {}).get(key, ())) for key in keys}
        grown = True
        while grown:  # an extra asked of a member activates more of its requirements
            grown = False
            for key in keys:
                for requirement in map(Requirement, self.meta[key].get_all("Requires-Dist") or []):
                    marker = requirement.marker
                    if marker and not any(marker.evaluate({"extra": extra}) for extra in ("", *active[key])):
                        continue
                    name = canonicalize_name(requirement.name)
                    if name not in self.local and not FIRST_PARTY.match(name):
                        continue
                    who = f"{environment}: {self.meta[key]['Name']} requires {requirement.name}"
                    if requirement.url:
                        raise PrepareError(f"{who} by URL; first-party packages come only from locally built wheels")
                    if name not in members:
                        where = "no selected source builds it"
                        if name in self.local:
                            source = dict(self.wheel_sources()).get(self.local[name], self.local[name])
                            where = f"it is built from {source} for a separate environment"
                        raise PrepareError(
                            f"{who}, which this environment does not include: {where} (integration error)")
                    member = members[name]
                    version = self.meta[member]["Version"]
                    if not requirement.specifier.contains(version, prereleases=True):
                        raise PrepareError(f"{who}{requirement.specifier}, but the local wheel is version {version}")
                    if requirement.extras - active[member]:
                        active[member] |= requirement.extras
                        grown = True

    def prepare(self):
        for folder in (self.output, self.logs, self.work, self.tmp, self.wheels):
            folder.mkdir(parents=True, exist_ok=True)
        print("==> copy source export", flush=True)
        shutil.copytree(self.source, self.src, symlinks=True)
        if _verified(self.src) != (self.components, self.manifest_digest):
            raise PrepareError("Copied export differs from the validated source")
        if self.whatsapp:
            self.adopt_whatsapp_helper()
        python = self.make_environment(self.output / "venv")
        for key, relative in self.wheel_sources():
            self.build(key, relative)

        # Every environment's first-party set is checked before any install can reach for a package.
        self.plan_first_party()
        host = [key for key, _ in ENGINES] + [EMAIL_ENGINE[0]] + ([PAPER_BRIDGE[0]] if self.paper else [])
        self.check_first_party("venv", [*host, HOST[0]], {HOST[0]: HOST_EXTRAS})
        if self.paper:
            self.check_first_party("paper-service-venv", [PAPER_SERVICE[0]])
            self.check_lock(self.src / "services/paper-service/requirements/runtime.lock")

        # Locked third-party files first; our wheels then may bring nothing the lock does not hold.
        install = [python, "-m", "pip", "install", "--no-deps"]
        lock = self.src / "qorqut-code/app/requirements.txt"
        self.run("install locked packages", [*install, "-r", lock])
        self.run("install host environment", [*install, *(self.built[key] for key in host),
                                              f"{self.built[HOST[0]]}[{','.join(HOST_EXTRAS)}]"])
        self.run("check host environment", [python, "-m", "pip", "check"])
        environments = {"venv": self.inventory(python)}
        if self.paper:
            paper = self.make_environment(self.output / "paper-service-venv")
            # The host's lock, not the runtime.lock checked above: kept as the tool has always behaved.
            self.run("install paper service requirements",
                     [paper, "-m", "pip", "install", "--require-hashes", "-r", lock])
            self.run("install paper service",
                     [paper, "-m", "pip", "install", "--no-deps", self.built[PAPER_SERVICE[0]]])
            environments["paper-service-venv"] = self.inventory(paper)
        self.write_receipt(environments)

    def inventory(self, python):
        result = subprocess.run([str(python), "-I", "-c", INVENTORY], cwd=self.work, env=self.env,
                                capture_output=True, text=True)
        if result.returncode:
            raise PrepareError(f"cannot list the packages of {python}: {result.stderr.strip()}")
        data = json.loads(result.stdout)
        first_party = []
        for name, version, url in data["distributions"]:
            if not FIRST_PARTY.match(canonicalize_name(name)):
                continue
            origin = Path(unquote(urlparse(url).path)) if url and url.startswith("file://") else None
            if origin is None or origin.parent != self.wheels or origin not in self.built.values():
                raise PrepareError(f"first-party package {name} {version} in {python.parent.parent.name} was not "
                                   "installed from a locally built wheel (an index or another source supplied it)")
            first_party.append(name)
        return {"python": data["python"], "first_party": sorted(first_party),
                "packages": {name: version for name, version, _ in data["distributions"]}}

    def owner(self, relative):
        holding = [component for component in self.components if relative == component["destination"]
                   or relative.startswith(component["destination"] + "/")]
        if not holding:
            raise PrepareError(f"{relative} is not covered by a component of SOURCE-MANIFEST.json")
        return max(holding, key=lambda component: len(component["destination"]))

    def write_receipt(self, environments):
        sources = dict(self.wheel_sources())
        wheels = []
        for key, path in self.built.items():
            metadata, component = self.meta[key], self.owner(sources[key])
            wheels.append({"key": key, "name": metadata["Name"], "version": metadata["Version"],
                           "file": f"wheels/{path.name}", "sha256": _sha256(path), "source": sources[key],
                           "component": component["name"], "commit": component["commit"], "tree": component["tree"],
                           "build_inputs_sha256": self.wheel_inputs[key], "reused": key in self.reused})
        receipt = {"format": 1, "state": "prepared-not-configured",
                   "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "python": sys.version.split()[0],
                   "selection": {"paper": self.paper, "whatsapp": bool(self.whatsapp)},
                   "source_components": self.components, "source_manifest_sha256": self.manifest_digest,
                   "wheels": wheels, "environments": environments, "not_included": NOT_INCLUDED}
        (self.output / "PREPARATION-RECEIPT.json").write_text(json.dumps(receipt, indent=2) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Prepare local source copies, first-party wheels and Python environments from an export.")
    parser.add_argument("--source-root", required=True, help="directory written by export-unified.py")
    parser.add_argument("--output", required=True, help="new or empty output directory")
    parser.add_argument("--with-paper", action="store_true",
                        help="also prepare the Paper service environment and host bridge")
    parser.add_argument("--with-whatsapp", type=Path, metavar="WHEEL",
                        help="also put the helper, build record and notices of this qorqut-whatsapp wheel (built by "
                             "extensions/whatsapp/tools/build.py from the same commit) into the WhatsApp extension "
                             "folder of the source copy; no wheel is installed (nothing is selected or started and "
                             "WhatsApp is not contacted)")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--wheel-cache", type=Path,
                       default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "qorqbot/wheels",
                       help="content-checked first-party wheel cache (default: user cache directory/qorqbot/wheels)")
    cache.add_argument("--no-wheel-cache", action="store_true", help="rebuild every first-party wheel")
    args = parser.parse_args(argv)
    try:
        if sys.version_info < (3, 12):
            raise PrepareError(f"Python 3.12 or newer is required; this is {sys.version.split()[0]}")
        if Requirement is None:
            raise PrepareError("the 'packaging' module (installed with pip or setuptools) is needed to read wheel "
                               "requirements")
        source, output = Path(args.source_root).resolve(), Path(os.path.abspath(args.output))
        if not source.is_dir():
            raise PrepareError("--source-root is not a directory")
        if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
            raise PrepareError("--output must be absent or an empty directory")
        if not output.exists() and not output.parent.is_dir():
            raise PrepareError("the parent directory of --output must exist")
        output = output.resolve() if output.exists() else output.parent.resolve() / output.name
        if inside(output, source) or inside(source, output):
            raise PrepareError("--output and --source-root must not contain one another")
        wheel_cache = None if args.no_wheel_cache else args.wheel_cache.resolve()
        if wheel_cache is not None and any(inside(wheel_cache, other) or inside(other, wheel_cache)
                                           for other in (source, output)):
            raise PrepareError("--wheel-cache must be separate from the source export and prepared output")
        preparer = Preparer(source, output, args.with_paper, wheel_cache,
                            whatsapp=args.with_whatsapp.resolve() if args.with_whatsapp else None)
        preparer.check_source()
        try:
            preparer.prepare()
        except PrepareError as exc:
            raise PrepareError(f"{exc}\nThe incomplete output remains at {output} for inspection; remove it before "
                               "retrying.") from exc
    except PrepareError as exc:
        print(f"prepare-local: error: {exc}", file=sys.stderr)
        return 1
    print(f"prepared (not configured, nothing started): {output}\nreceipt: {output / 'PREPARATION-RECEIPT.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
