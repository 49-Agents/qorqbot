#!/usr/bin/env python3
"""Prepare owned local source copies, first-party wheels and Python environments from an exported source tree.

    prepare-local.py --source-root EXPORTED_DIRECTORY --output NEW_DIRECTORY [--with-paper] [--with-whatsapp WHEEL]

``--source-root`` is the output of ``export-unified.py`` (it must carry ``SOURCE-MANIFEST.json``) with this layout:

    qorqut-code/ (app/, with qorqut-operations/, qorqut-context/, dashboard/ filled by their own components;
                  extensions/treg/, extensions/openrouter/, extensions/slack/, extensions/whatsapp/, extensions/google/ (the
                  Google connection: Gmail under the built-in email engine, and Google Calendar), extensions/fastmail/ (Fastmail
                  mail under the built-in email engine, and the Fastmail calendar) and extensions/telegram/ (the owner's own
                  Telegram, paired after set-up) are built-in extension folders and always travel with it)
    qorqut-agentic/src/qorqut_agentic/resources/defaults/   dependencies/{document-history,email-management}/
    services/email-engine/ (always: the engine every installation runs as a child of the service)
    extensions/qorqut-paper/ and services/paper-service/
        (only for the selected extension; a standard preparation does not need the Paper service)

The export is copied to ``OUTPUT/src`` and never modified; symlinks that are absolute or resolve outside it are refused before
anything is copied. Unchanged pure-Python wheels are reused from a content-checked local cache; other wheels are built from
that copy into ``OUTPUT/wheels``. Use ``--no-wheel-cache`` for a cold build. Before anything is installed, each
environment's first-party requirements (extras and markers applied) are reconciled against the wheels selected for it: a
requirement that is a URL, has no wheel among the selected sources, belongs to another environment or is not satisfied by the
local version is an integration error. Each environment is then installed with its complete first-party set as explicit wheel
files, and every first-party distribution found afterwards must come from one of them. Third-party dependencies use the normal
package index and cache (pip configuration files and requirement/constraint/find-links/target/prefix/user overrides in the
ambient environment are ignored), installed only into the owned environments:

    OUTPUT/venv                  host (service extra, retained constraints), the email engine wheel and selected extension wheels
    OUTPUT/paper-service-venv    the Paper service (--with-paper), from its hash-locked runtime requirements

The email engine (``qorqut-engine-email``, built from ``services/email-engine``) is in every preparation: its wheel is installed
into the host environment, where the service starts it as ``python -m engine_email``. It needs no third-party package the host
does not already have (httpx, pydantic, starlette, uvicorn and cryptography are in the host's constraints).

Fastmail is one built-in extension under the extension contract (``qorqut-code/extensions/fastmail``: manifest, plugin part and
``code/``). Its folder is part of the source copy like any other source, so no Fastmail wheel is built, installed or recorded, no
separate email-engine environment is prepared and there is no flag for it: Fastmail uses the built-in email engine, and the
calendar parser it needs is in the host's own constraints. Nothing here selects it or gives it a token: Qorqbot finds the folder
at start, Ordubashy asks the owner for a Fastmail API token, and nothing here contacts Fastmail. A receipt made before
(``selection.fastmail``, a ``qorqut-fastmail`` wheel and an ``email-engine-venv``) stays readable to the checks that read receipts.

Google is one built-in extension under the extension contract (``qorqut-code/extensions/google``: manifest, plugin part and
``code/``). Its folder is part of the source copy like any other source, so no Google wheel is built, installed or recorded and
there is no flag for it. Nothing here selects it or gives it a key: Qorqbot finds the folder at start, Ordubashy connects the
owner's Google when asked, and nothing here reads a credential or contacts Google. A receipt made before (``selection.google`` and
a ``qorqut-google`` wheel) stays readable to the checks that read receipts.

treg is one built-in extension under the extension contract (``qorqut-code/extensions/treg``: manifest, plugin part and
``code/``). Its folder is part of the source copy like any other source, so no treg wheel is built, installed or recorded and
there is no flag for it. Nothing here selects it or gives it a key: Qorqbot finds the folder at start, the owner sets the key up
on its card, and nothing here contacts treg.

OpenRouter is the same: one built-in extension under the extension contract (``qorqut-code/extensions/openrouter``). Its folder
is part of the source copy, so no OpenRouter wheel is built, installed or recorded and there is no flag for it. Nothing here
selects it or gives it a key: Qorqbot finds the folder at start, the owner signs in with OpenRouter or pastes a key on its card,
and nothing here contacts OpenRouter. A receipt made before (``selection.openrouter`` and a ``qorqut-openrouter`` wheel) stays
readable to the checks that read receipts.

Slack is the same: one built-in extension under the extension contract (``qorqut-code/extensions/slack``). Its folder is part of
the source copy, so no Slack wheel is built, installed or recorded and there is no flag for it. Nothing here selects it or
connects it: Qorqbot finds the folder at start, the owner types the two Slack keys on its card or Ordubashy hands them in, and
nothing here contacts Slack. A receipt made before (``selection.slack`` and a ``qorqut-slack`` wheel) stays readable to the checks
that read receipts.

WhatsApp is one built-in extension under the extension contract (``qorqut-code/extensions/whatsapp``: manifest, plugin part and
``code/``). Its folder is part of the source copy, so no WhatsApp wheel is installed or recorded; the helper program it runs is
compiled by the extension's own build (``qorqut-code/extensions/whatsapp/tools/build.py``, a Go build this tool never runs).

``--with-whatsapp WHEEL`` names the wheel that build packed the helper into. The wheel is accepted only when every file it shares
with ``qorqut-code/extensions/whatsapp/code`` of this export has the export's bytes, it is ``qorqut-whatsapp`` at the version of
that folder's ``pyproject.toml``, and its only other files are the helper, its build record, its notices and the wheel metadata.
Those three are then unpacked into ``OUTPUT/src/qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/`` (the helper executable)
and the copy's ``SOURCE-MANIFEST.json`` is sealed again for the files the copy gained, so the copy still verifies as the source
the preparation records. Nothing from the wheel is installed, no wheel is kept in ``OUTPUT/wheels`` and the receipt carries no
WhatsApp wheel row; ``selection.whatsapp`` records that a helper was supplied. Nothing is selected, linked or started here;
nothing contacts WhatsApp.

The result is a preparation receipt (``OUTPUT/PREPARATION-RECEIPT.json``), not a configured or running instance: this tool
creates no owner identity or configuration, provisions no OS service or native CLI, builds no Node or Go component, starts
nothing and contacts no provider.
"""
from __future__ import annotations

import importlib.util
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import zipfile
from collections import Counter
from datetime import datetime, timezone
from email.parser import Parser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

try:                                                   # the parser that ships with packaging, or pip's vendored copy of it
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    try:
        from pip._vendor.packaging.requirements import Requirement
        from pip._vendor.packaging.utils import canonicalize_name
    except ImportError:
        Requirement = canonicalize_name = None

# (receipt key, source directory under the export) of the wheels the host environment needs before the host itself.
_spec = importlib.util.spec_from_file_location("qorqut_source_snapshot", Path(__file__).resolve().parents[1] / "app/qorqut/source_snapshot.py")
_snapshot = importlib.util.module_from_spec(_spec)
exec(compile(Path(_spec.origin).read_bytes(), _spec.origin, "exec"), _snapshot.__dict__)

ENGINES = [("qorqut-agentic", "qorqut-agentic"), ("qorqut-operations", "qorqut-code/qorqut-operations"), ("qorqut-context", "qorqut-code/qorqut-context"),
           ("qorqut-system", "qorqut-system"), ("document-history", "dependencies/document-history")]
HOST = ("host", "qorqut-code/app")
EMAIL_ENGINE = ("email-engine", "services/email-engine")
# The WhatsApp extension folder and its code part. The helper build packs the helper into a ``qorqut-whatsapp`` wheel whose
# members are named from ``code/``; only the files below are taken from it.
WHATSAPP_FOLDER = "qorqut-code/extensions/whatsapp"
WHATSAPP_CODE = WHATSAPP_FOLDER + "/code"
WHATSAPP_WHEEL = "qorqut-whatsapp"
# Wheel members that its helper build adds; every other package file must equal the export's.
WHATSAPP_BUILT = ("qorqut_whatsapp/bin/whatsapp-personal", "qorqut_whatsapp/build.json", "qorqut_whatsapp/third_party/")
WHATSAPP_HELPER = "qorqut_whatsapp/bin/whatsapp-personal"
PAPER_SERVICE = ("paper-service", "services/paper-service")
PAPER_BRIDGE = ("qorqut-paper", "extensions/qorqut-paper")

REQUIRED = ["qorqut-agentic/pyproject.toml", "qorqut-system/pyproject.toml", "qorqut-code/app/pyproject.toml", "qorqut-code/app/requirements.txt", "qorqut-code/app/package-sources.json",
            "qorqut-code/qorqut-operations/pyproject.toml", "qorqut-code/qorqut-context/pyproject.toml", "qorqut-code/dashboard/index.html",
            "qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles", "dependencies/document-history/pyproject.toml",
            "qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/email/plugin.yaml",
            "services/email-engine/pyproject.toml"]
REQUIRED_PAPER = ["extensions/qorqut-paper/pyproject.toml", "services/paper-service/pyproject.toml", "services/paper-service/requirements/runtime.lock"]
REQUIRED_WHATSAPP = [WHATSAPP_CODE + "/pyproject.toml"]

NOT_INCLUDED = ["owner identity and installation configuration", "operating-system services", "native coding CLIs", "browser runtime (npm)",
                "WhatsApp tool (Go build)", "Paper web UI artifact (npm build)", "any started process or provider contact"]

# Lists installed distributions of one environment: name, version, direct-URL of explicit file installs.
INVENTORY = """
import importlib.metadata as m, json, sys
rows = []
for d in m.distributions():
    name = d.metadata["Name"]
    if name:
        direct = d.read_text("direct_url.json")
        rows.append([name, d.version, json.loads(direct).get("url") if direct else None])
print(json.dumps({"python": sys.version.split()[0], "distributions": sorted(rows, key=lambda row: row[0].lower())}))
"""


class PrepareError(Exception):
    pass


FIRST_PARTY = re.compile(r"qorqut-")
# The build tools, each held to one version and its checksums (tools/python_lock.py writes it).
TOOLS_LOCK = Path(__file__).with_name("requirements.txt")
HOST_EXTRAS = ("service",)
# The only pip settings taken from the ambient environment: index, network and cache selection for third-party packages.
PIP_KEEP = {"PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CERT", "PIP_CLIENT_CERT", "PIP_PROXY", "PIP_CACHE_DIR",
            "PIP_NO_CACHE_DIR", "PIP_TIMEOUT", "PIP_RETRIES"}


def inside(path, parent):
    return path == parent or parent in path.parents


class Preparer:
    def __init__(self, source, output, paper, wheel_cache=None, whatsapp=None):
        self.source, self.output, self.paper = source, output, paper
        self.whatsapp = whatsapp                       # the helper build's qorqut-whatsapp wheel, or None
        self.wheel_cache = wheel_cache
        self.wheel_inputs, self.reused = {}, set()
        self.build_python = None                       # made by the first wheel that has to be built
        self.src, self.wheels, self.logs = output / "src", output / "wheels", output / "logs"
        self.work, self.tmp = output / "build", output / "build" / "tmp"
        self.built, self.meta, self.step = {}, {}, 0
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"} and not key.startswith("GIT_")
                    and (not key.startswith("PIP_") or key in PIP_KEEP)}
        self.env.update(PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1",
                        TMPDIR=str(self.tmp))

    # --- inputs -----------------------------------------------------------------------------------------------------
    def check_links(self):
        """No symlink anywhere in the export may be absolute or resolve outside it (nothing is built through an external link)."""
        escaping = []
        for directory, names, files in os.walk(self.source):         # links are never followed: a linked directory is listed, not entered
            for entry in (*names, *files):
                path = Path(directory) / entry
                if path.is_symlink() and (os.path.isabs(os.readlink(path)) or not inside(Path(os.path.realpath(path)), self.source)):
                    escaping.append(path.relative_to(self.source).as_posix())
        if escaping:
            raise PrepareError("the source export contains symlinks that are absolute or resolve outside it: "
                               + ", ".join(escaping[:5]) + (f" (and {len(escaping) - 5} more)" if len(escaping) > 5 else ""))

    def check_source(self):
        self.check_links()
        required = (REQUIRED + (REQUIRED_PAPER if self.paper else [])
                    + (REQUIRED_WHATSAPP if self.whatsapp else []))
        missing = [name for name in required if not (self.source / name).exists()]
        if missing:
            empty = [name for name in ("qorqut-operations", "qorqut-context", "dashboard")
                     if (self.source / "qorqut-code" / name).is_dir() and not any((self.source / "qorqut-code" / name).iterdir())]
            hint = f"; empty gitlink locations that need their own source component: {', '.join(empty)}" if empty else ""
            raise PrepareError("the source export is incomplete, missing: " + ", ".join(missing) + hint)
        try:
            manifest, self.manifest_digest = _snapshot.validate_export(self.source)
            self.components = manifest["components"]
        except (OSError, ValueError) as exc:
            raise PrepareError(str(exc)) from exc
        for _, relative in self.wheel_sources():
            if (self.source / relative / ".git").exists():
                raise PrepareError(f"{relative} is a Git checkout, not an export; use export-unified.py")

    def wheel_sources(self):
        sources = [*ENGINES, EMAIL_ENGINE, HOST]
        if self.paper:
            sources += [PAPER_SERVICE, PAPER_BRIDGE]
        return sources

    # --- subprocess and files ---------------------------------------------------------------------------------------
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
        """The hash-locked third-party requirements of the Paper service must not name a first-party package."""
        for line in path.read_text().splitlines():
            match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if match and FIRST_PARTY.match(canonicalize_name(match.group(1))):
                raise PrepareError(f"paper-service-venv: {path.name} lists the first-party package {match.group(1)}")

    def make_environment(self, directory):
        self.run(f"create {directory.name}", [sys.executable, "-m", "venv", directory])
        return directory / "bin" / "python"

    def build(self, key, relative):
        # Hash bytes/modes/links, not Git SHA or timestamps: an unrelated commit
        # must not rebuild this package, and a changed resource must invalidate it.
        inputs = {"source": _snapshot.snapshot_sha256(self.src / relative),
                  "python": sys.version, "platform": sysconfig.get_platform(),
                  "builder": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  "tools": hashlib.sha256(TOOLS_LOCK.read_bytes()).hexdigest(),
                  "snapshot": hashlib.sha256(Path(_spec.origin).read_bytes()).hexdigest()}
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        self.wheel_inputs[key] = fingerprint
        cached = self.cached_wheel(fingerprint)
        if cached is not None:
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
            self.meta[key] = Parser().parsestr(archive.read(member).decode())
        return wheel

    def adopt_whatsapp_helper(self):
        """Take the helper, its build record and its notices out of the helper build's wheel and put them into the source copy
        beside the extension's code, after proving that the rest of the wheel is this export's.

        Only ``WHATSAPP_BUILT`` is taken, and only under ``qorqut_whatsapp/`` of the extension's ``code/``: a name that is
        absolute, climbs out with ``..`` or is a link is refused, as is a file the export already holds or a folder on the way
        that is a link. The helper is written executable (0o755) and the other files 0o644, as far as this process's umask
        allows. Nothing is installed and nothing of the wheel is kept."""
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
            members = {info.filename: info for info in archive.infolist()}
            for name in names:
                if name.endswith("/") or name.split("/", 1)[0].endswith(".dist-info"):
                    continue
                if any(name == built or (built.endswith("/") and name.startswith(built)) for built in WHATSAPP_BUILT):
                    info = members[name]
                    parts = PurePosixPath(name).parts
                    kind = stat.S_IFMT(info.external_attr >> 16)
                    if (name.startswith("/") or "\\" in name or ".." in parts or "" in name.split("/")
                            or any(ord(character) < 32 for character in name)):
                        raise PrepareError(f"the WhatsApp wheel file {name} is not a name inside {WHATSAPP_CODE}/{package.name}")
                    if kind and kind != stat.S_IFREG:
                        raise PrepareError(f"the WhatsApp wheel file {name} is a link or another special file")
                    if info.file_size > _snapshot.MAX_FILE:
                        raise PrepareError(f"the WhatsApp wheel file {name} is larger than the source snapshot allows")
                    taken.append(info)
                    continue
                path = root / name
                if ".." in Path(name).parts or path.is_symlink() or not path.is_file() or path.read_bytes() != archive.read(name):
                    raise PrepareError(f"the WhatsApp wheel file {name} is not the export's {WHATSAPP_CODE}/{name}")
            missing = [built for built in WHATSAPP_BUILT if not any(n == built or (built.endswith("/") and n.startswith(built))
                                                                    for n in names)]
            if missing:
                raise PrepareError("the WhatsApp wheel lacks its built " + ", ".join(missing))
            try:
                member = next(name for name in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", name))
            except StopIteration:
                raise PrepareError("the WhatsApp wheel has no distribution METADATA") from None
            metadata = Parser().parsestr(archive.read(member).decode())
            project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
            if metadata["Name"] != project["name"] or metadata["Version"] != project["version"] or project["name"] != WHATSAPP_WHEEL:
                raise PrepareError("the WhatsApp wheel is not qorqut-whatsapp at the export's version")
            for info in taken:                      # every refusal comes before the first file is written
                if os.path.lexists(root / info.filename):
                    raise PrepareError(f"the export already holds {WHATSAPP_CODE}/{info.filename}")
                folder = package
                for part in PurePosixPath(info.filename).parts[1:-1]:
                    folder = folder / part
                    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                        raise PrepareError(f"{WHATSAPP_CODE}/{folder.relative_to(root).as_posix()} is a link or not a folder")
            for info in taken:
                target = root / info.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                # A new file, so a link of that name makes this refuse; the mode is the process's own mask applied to 0o755
                # for the helper and 0o644 for the rest.
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                                     0o755 if info.filename == WHATSAPP_HELPER else 0o644)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(archive.read(info))
                if info.filename == WHATSAPP_HELPER and not os.access(target, os.X_OK):
                    raise PrepareError(f"the WhatsApp helper in {WHATSAPP_CODE} is not executable; check this process's umask")
        self.seal_source()

    def seal_source(self):
        """Record the files the copy gained in its source manifest, the way ``runtime_source.py project`` records the files it
        leaves out: the manifest names each component's content digest, and the copy is checked against it again by the build,
        by the installation's initialization and by ``check_installed_host.py``. The commit and tree of every component stay the
        export's; only the content digest of the component that holds the extension folder changes."""
        manifest_file = self.src / "SOURCE-MANIFEST.json"
        manifest = _snapshot.validate_manifest(json.loads(manifest_file.read_text(), object_pairs_hook=_snapshot.unique_object))
        owner = self.owner(WHATSAPP_FOLDER)
        for component in manifest["components"]:
            if component["name"] == owner["name"]:
                component["snapshot_sha256"] = _snapshot.component_digest(self.src, component, manifest["components"])
        manifest_file.write_bytes(_snapshot.canonical(manifest) + b"\n")
        try:
            sealed, self.manifest_digest = _snapshot.validate_export(self.src)
        except (OSError, ValueError) as exc:
            raise PrepareError(str(exc)) from exc
        self.components = sealed["components"]

    def cached_wheel(self, fingerprint):
        if self.wheel_cache is None:
            return None
        entry = self.wheel_cache / fingerprint
        try:
            record = json.loads((entry / "wheel.json").read_text())
            name = record["file"]
            if (record["inputs"] != fingerprint or Path(name).name != name
                    or not name.endswith("-py3-none-any.whl")):
                return None
            wheel = entry / name
            if wheel.is_symlink() or hashlib.sha256(wheel.read_bytes()).hexdigest() != record["sha256"]:
                return None
            with zipfile.ZipFile(wheel) as archive:
                if archive.testzip() is not None:
                    return None
            return wheel
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            return None  # Missing, partial or corrupt caches are misses, never evidence.

    def cache_wheel(self, fingerprint, wheel):
        if self.wheel_cache is None or not wheel.name.endswith("-py3-none-any.whl"):
            return
        # Atomic immutable entries: concurrent preparations never observe a
        # half-written wheel. Cache problems do not make preparation unavailable.
        try:
            self.wheel_cache.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".partial-", dir=self.wheel_cache) as folder:
                stage = Path(folder) / "entry"
                stage.mkdir()
                shutil.copy2(wheel, stage / wheel.name)
                (stage / "wheel.json").write_text(json.dumps({"inputs": fingerprint, "file": wheel.name,
                    "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}) + "\n")
                stage.rename(self.wheel_cache / fingerprint)
        except OSError:
            pass

    def build_wheel(self, key, relative):
        if self.build_python is None:                  # only when some wheel is not in the cache
            python = self.make_environment(self.work / "build-venv")
            self.run("install build tools", [python, "-m", "pip", "install", "-r", TOOLS_LOCK])
            self.build_python = python
        build_source = self.work / "sources" / key
        shutil.copytree(self.src / relative, build_source, symlinks=True)
        before = set(self.wheels.iterdir())
        self.run(f"build wheel {key}", [self.build_python, "-m", "pip", "wheel", "--no-build-isolation", "--no-deps",
                                         "--wheel-dir", self.wheels, build_source])
        new = [path for path in set(self.wheels.iterdir()) - before if path.suffix == ".whl"]
        if len(new) != 1:
            raise PrepareError(f"building {relative} produced {len(new)} wheels; expected exactly one")
        return new[0]

    # --- first-party rule, applied before anything is installed ---------------------------------------------------------
    def plan_first_party(self):
        """Normalized distribution name -> build key of every local wheel; the same distribution twice is an error."""
        self.local = {}
        for key, message in self.meta.items():
            name = canonicalize_name(message["Name"])
            if name in self.local:
                raise PrepareError(f"two selected sources build the first-party distribution {name}: {self.local[name]} and {key}")
            self.local[name] = key

    def check_first_party(self, environment, keys, extras=None):
        """Reconcile every active first-party requirement of one environment's wheels with the wheels selected for it."""
        members = {canonicalize_name(self.meta[key]["Name"]): key for key in keys}
        selected = {key: set((extras or {}).get(key, ())) for key in keys}
        changed = True
        while changed:                                       # extras named by a first-party dependency activate its requirements
            changed = False
            for key in keys:
                for line in self.meta[key].get_all("Requires-Dist") or []:
                    requirement = Requirement(line)
                    if requirement.marker and not any(requirement.marker.evaluate({"extra": extra}) for extra in ("", *selected[key])):
                        continue
                    name = canonicalize_name(requirement.name)
                    if not (name in self.local or FIRST_PARTY.match(name)):
                        continue
                    who = f"{environment}: {self.meta[key]['Name']} requires {requirement.name}"
                    if requirement.url:
                        raise PrepareError(f"{who} by URL; first-party packages come only from locally built wheels")
                    if name not in members:
                        where = (f"it is built from {dict(self.wheel_sources()).get(self.local[name], self.local[name])} for a separate environment"
                                 if name in self.local else "no selected source builds it")
                        raise PrepareError(f"{who}, which this environment does not include: {where} (integration error)")
                    version = self.meta[members[name]]["Version"]
                    if not requirement.specifier.contains(version, prereleases=True):
                        raise PrepareError(f"{who}{requirement.specifier}, but the local wheel is version {version}")
                    new = set(requirement.extras) - selected[members[name]]
                    if new:
                        selected[members[name]] |= new
                        changed = True

    # --- the run ----------------------------------------------------------------------------------------------------
    def prepare(self):
        for directory in (self.output, self.logs, self.work, self.tmp, self.wheels):
            directory.mkdir(parents=True, exist_ok=True)
        print("==> copy source export", flush=True)
        shutil.copytree(self.source, self.src, symlinks=True)
        try:
            copied, copied_digest = _snapshot.validate_export(self.src)
            if copied["components"] != self.components or copied_digest != self.manifest_digest:
                raise PrepareError("Copied export differs from the validated source")
        except (OSError, ValueError) as exc:
            raise PrepareError(str(exc)) from exc
        if self.whatsapp:
            self.adopt_whatsapp_helper()
        venv, paper_venv = (self.output / name for name in ("venv", "paper-service-venv"))
        python = self.make_environment(venv)
        for key, relative in self.wheel_sources():
            self.build(key, relative)

        # Every environment's first-party set is fixed and checked here, before any install can reach for a package.
        wheel = self.built
        self.plan_first_party()
        host = [key for key, _ in ENGINES] + [EMAIL_ENGINE[0]] + (["qorqut-paper"] if self.paper else [])
        self.check_first_party("venv", [*host, "host"], {"host": HOST_EXTRAS})
        lock = self.src / "services/paper-service/requirements/runtime.lock"
        if self.paper:
            self.check_first_party("paper-service-venv", ["paper-service"])
            self.check_lock(lock)

        # The lock first: exact files only. Then our own wheels, which may not bring anything the lock does not hold.
        lock = self.src / "qorqut-code/app/requirements.txt"
        self.run("install locked packages", [python, "-m", "pip", "install", "--no-deps", "-r", lock])
        self.run("install host environment", [python, "-m", "pip", "install", "--no-deps", *(wheel[key] for key in host),
                                              f"{wheel['host']}[{','.join(HOST_EXTRAS)}]"])
        self.run("check host environment", [python, "-m", "pip", "check"])
        environments = {"venv": self.inventory(python)}

        if self.paper:
            paper_python = self.make_environment(paper_venv)
            self.run("install paper service requirements", [paper_python, "-m", "pip", "install", "--require-hashes", "-r", lock])
            self.run("install paper service", [paper_python, "-m", "pip", "install", "--no-deps", wheel["paper-service"]])
            environments["paper-service-venv"] = self.inventory(paper_python)
        self.write_receipt(environments)

    def inventory(self, python):
        result = subprocess.run([str(python), "-I", "-c", INVENTORY], cwd=self.work, env=self.env, capture_output=True, text=True)
        if result.returncode:
            raise PrepareError(f"cannot list the packages of {python}: {result.stderr.strip()}")
        data = json.loads(result.stdout)
        first_party = []
        for name, version, url in data["distributions"]:
            if not FIRST_PARTY.match(canonicalize_name(name)):
                continue
            installed_from = Path(unquote(urlparse(url).path)) if url and url.startswith("file://") else None
            if installed_from is None or installed_from.parent != self.wheels or installed_from not in self.built.values():
                raise PrepareError(f"first-party package {name} {version} in {python.parent.parent.name} was not installed from a "
                                   "locally built wheel (an index or another source supplied it)")
            first_party.append(name)
        return {"python": data["python"], "first_party": sorted(first_party),
                "packages": {name: version for name, version, _ in data["distributions"]}}

    def owner(self, relative):
        owners = [c for c in self.components if relative == c["destination"] or relative.startswith(c["destination"] + "/")]
        if not owners:
            raise PrepareError(f"{relative} is not covered by a component of SOURCE-MANIFEST.json")
        return max(owners, key=lambda c: len(c["destination"]))

    def write_receipt(self, environments):
        sources = dict(self.wheel_sources())
        wheels = []
        for key, path in self.built.items():
            metadata = self.meta[key]
            component = self.owner(sources[key])
            wheels.append({"key": key, "name": metadata["Name"], "version": metadata["Version"], "file": f"wheels/{path.name}",
                           "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "source": sources[key],
                           "component": component["name"], "commit": component["commit"], "tree": component["tree"],
                           "build_inputs_sha256": self.wheel_inputs[key], "reused": key in self.reused})
        selection = {"paper": self.paper, "whatsapp": bool(self.whatsapp)}
        receipt = {"format": 1, "state": "prepared-not-configured", "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "python": sys.version.split()[0], "selection": selection,
                   "source_components": self.components, "source_manifest_sha256": self.manifest_digest, "wheels": wheels, "environments": environments, "not_included": NOT_INCLUDED}
        (self.output / "PREPARATION-RECEIPT.json").write_text(json.dumps(receipt, indent=2) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepare local source copies, first-party wheels and Python environments from an export.")
    parser.add_argument("--source-root", required=True, help="directory written by export-unified.py")
    parser.add_argument("--output", required=True, help="new or empty output directory")
    parser.add_argument("--with-paper", action="store_true", help="also prepare the Paper service environment and host bridge")
    parser.add_argument("--with-whatsapp", type=Path, metavar="WHEEL",
                        help="also put the helper, build record and notices of this qorqut-whatsapp wheel (built by "
                             "extensions/whatsapp/tools/build.py from the same commit) into the WhatsApp extension folder of the source "
                             "copy; no wheel is installed (nothing is selected or started and WhatsApp is not contacted)")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--wheel-cache", type=Path,
                       default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "qorqbot/wheels",
                       help="content-checked first-party wheel cache (default: user cache directory/qorqbot/wheels)")
    cache.add_argument("--no-wheel-cache", action="store_true", help="rebuild every first-party wheel")
    arguments = parser.parse_args(argv)
    try:
        if sys.version_info < (3, 12):
            raise PrepareError(f"Python 3.12 or newer is required; this is {sys.version.split()[0]}")
        if Requirement is None:
            raise PrepareError("the 'packaging' module (installed with pip or setuptools) is needed to read wheel requirements")
        source, output = Path(arguments.source_root).resolve(), Path(os.path.abspath(arguments.output))
        if not source.is_dir():
            raise PrepareError("--source-root is not a directory")
        if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
            raise PrepareError("--output must be absent or an empty directory")
        if not output.exists() and not output.parent.is_dir():
            raise PrepareError("the parent directory of --output must exist")
        output = output.resolve() if output.exists() else output.parent.resolve() / output.name
        if inside(output, source) or inside(source, output):
            raise PrepareError("--output and --source-root must not contain one another")
        wheel_cache = None if arguments.no_wheel_cache else arguments.wheel_cache.resolve()
        if wheel_cache is not None and any(inside(wheel_cache, p) or inside(p, wheel_cache) for p in (source, output)):
            raise PrepareError("--wheel-cache must be separate from the source export and prepared output")
        preparer = Preparer(source, output, arguments.with_paper, wheel_cache,
                            whatsapp=arguments.with_whatsapp.resolve() if arguments.with_whatsapp else None)
        preparer.check_source()
        try:
            preparer.prepare()
        except PrepareError as exc:
            raise PrepareError(f"{exc}\nThe incomplete output remains at {output} for inspection; remove it before retrying.") from exc
    except PrepareError as exc:
        print(f"prepare-local: error: {exc}", file=sys.stderr)
        return 1
    print(f"prepared (not configured, nothing started): {output}\nreceipt: {output / 'PREPARATION-RECEIPT.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
