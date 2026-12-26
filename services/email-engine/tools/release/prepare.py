#!/usr/bin/env python3
"""Prepare a NEW installed email-engine environment from one pinned source commit.

    prepare.py --repo QORQBOT_PUBLIC_CHECKOUT --commit FULL_SHA --output NEW_DIRECTORY
                            [--node NODE22] [--python PYTHON312] [--pins FILE] [--expect-lock FILE]

Everything happens under NEW_DIRECTORY, which must not exist and must not be inside the checkout:

    src/email-engine/            exact export of --commit (git archive; the checkout is only read)
    wheelhouse/ requirements.lock  third-party wheels for --pins and their sha256 pins
    wheels/                      the engine wheel built from the export
    email-engine-venv/           venv holding the hash-pinned third-party set and the engine wheel
    ...site-packages/engine_email/node_modules   `npm ci` of the engine's package-lock.json, run IN the
                                 installed engine_email directory, i.e. adjacent to the installed outlook_bridge.mjs
                                 that outlook_web.py launches (Path(__file__).with_name("outlook_bridge.mjs"))
    logs/ SOURCE-MANIFEST.json BUILD-RECEIPT.json INSTALLED-ENGINE-EMAIL.sha256 NODE-MODULES.sha256 SYMLINKS.txt SHA256SUMS

It starts no service, reads no configuration or data, contacts no provider, opens no browser, runs no engine code,
test or readiness check, and touches no other environment. Network use is limited to package downloads (PyPI wheels
and setuptools for the build, the npm registry for the locked tarball), served from the local pip/npm caches when present.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

NODE_VERSION = "v22.22.0"
CLIENT, CLIENT_VERSION = "playwright-core", "1.63.0"
ENGINE_WHEEL = "qorqut_engine_email-0.2.0-py3-none-any.whl"
SUBDIRECTORY = "services/email-engine"
NPM_ARGS = ("ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund")
MANIFESTS = {"package.json", "package-lock.json"}
CODE = {".py", ".mjs"}
PIP_SETTINGS = {"PIP_" + name for name in ("INDEX_URL", "EXTRA_INDEX_URL", "TRUSTED_HOST", "CERT", "CLIENT_CERT", "PROXY",
    "CACHE_DIR", "NO_CACHE_DIR", "TIMEOUT", "RETRIES")}


class PrepareError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise PrepareError(message)


def sha256_file(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def walk_files(root, skip_dirs=()):
    """Regular files in the order of their relative paths; links are neither listed nor followed."""
    found = []
    for directory, names, files in os.walk(root):
        names[:] = [name for name in names if name not in skip_dirs]
        found += (Path(directory, name) for name in files)
    return sorted((path for path in found if path.is_file() and not path.is_symlink()),
        key=lambda path: path.relative_to(root).as_posix())


def manifest_lines(root, skip_dirs=()):
    return [f"{sha256_file(path)}  ./{path.relative_to(root).as_posix()}" for path in walk_files(root, skip_dirs)]


def text_of(lines):
    return "\n".join(lines) + "\n"


def tree_digest(lines):
    return hashlib.sha256(text_of(lines).encode()).hexdigest()


def canonical(name):
    return re.sub(r"[-_.]+", "_", name).lower()


def load(path):
    return json.loads(path.read_text())


class Preparer:
    def __init__(self, args):
        self.repo, self.commit = Path(args.repo).resolve(), args.commit
        self.out, self.node, self.python = Path(args.output).absolute(), Path(args.node), Path(args.python)
        self.pins, self.expect_lock = Path(args.pins), Path(args.expect_lock) if args.expect_lock else None
        self.logs, self.tmp, self.build = (self.out / name for name in ("logs", "tmp", "build"))
        self.commands = []
        # Settings of the caller that could change what is built are left out.
        self.env = {key: value for key, value in os.environ.items()
            if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"} and not key.startswith(("GIT_", "NPM_CONFIG_", "npm_config_"))
            and (key in PIP_SETTINGS or not key.startswith("PIP_"))}
        self.env.update(PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1",
            TMPDIR=str(self.tmp), NPM_CONFIG_UPDATE_NOTIFIER="false")

    # Processes

    def run(self, name, argv, cwd=None, env=None):
        """Runs one step of the build; its output goes to a numbered log and its command into the receipt."""
        argv, step, started = [str(value) for value in argv], len(self.commands) + 1, time.monotonic()
        log = self.logs / f"{step:02d}-{name}.log"
        with log.open("wb") as file:
            status = subprocess.run(argv, cwd=cwd, env=env or self.env, stdin=subprocess.DEVNULL, stdout=file,
                stderr=subprocess.STDOUT, check=False).returncode
        self.commands.append({"step": step, "name": name, "argv": argv, "cwd": str(cwd) if cwd else None,
            "returncode": status, "seconds": round(time.monotonic() - started, 1), "log": log.relative_to(self.out).as_posix()})
        require(status == 0, f"{name} failed with exit {status}; see {log}")
        return log

    def capture(self, argv, cwd=None, env=None):
        return subprocess.run([str(value) for value in argv], cwd=cwd, env=env or self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout.decode().strip()

    def git(self, *args):
        return self.capture(["git", "-C", self.repo, *args])

    def pip(self, name, *args, env=None):
        return self.run(name, [self.vpython, "-m", "pip", *args], env=env)

    @property
    def node_env(self):
        return {**self.env, "PATH": f"{self.node_dir}{os.pathsep}{self.env['PATH']}"}

    # Steps

    def preflight(self):
        require(re.fullmatch("[0-9a-f]{40}", self.commit), "--commit must be a full 40-hex commit id")
        require(not self.out.resolve().is_relative_to(self.repo), f"output may not be under {self.repo}")
        require(not self.out.exists() and not self.out.is_symlink(), "output already exists; refusing to overwrite an artifact")
        self.node_version = self.capture([self.node, "--version"])
        require(self.node_version == NODE_VERSION, f"node is {self.node_version}; this artifact is configured for {NODE_VERSION}")
        self.node_dir = self.node.resolve().parent
        self.npm = self.node_dir / "npm"
        require(self.npm.exists(), "npm is not beside the selected node")
        self.npm_version = self.capture([self.npm, "--version"], env=self.node_env)
        require(self.git("rev-parse", self.commit + "^{commit}") == self.commit,
            "commit does not resolve to itself in the checkout")
        for directory in (self.out, self.logs, self.tmp, self.build):
            directory.mkdir(parents=True, exist_ok=True)

    def export_source(self):
        subtree = f"{self.commit}:{SUBDIRECTORY}"
        self.source = self.out / "src" / "email-engine"
        self.source.mkdir(parents=True)
        archive = self.source.with_name(f"email-engine-{self.commit[:7]}.tar")
        self.run("git-archive", ["git", "-C", self.repo, "archive", "--format=tar", f"--output={archive}", subtree])
        with tarfile.open(archive) as tar:
            tar.extractall(self.source, filter="data")
        self.archive_sha256, self.source_files = sha256_file(archive), manifest_lines(self.source)
        self.tree, self.parent = self.git("rev-parse", subtree), self.git("rev-parse", self.commit + "^")
        self.commit_time = int(self.git("log", "-1", "--format=%ct", self.commit))
        self.commit_subject = self.git("log", "-1", "--format=%s", self.commit)
        for name in ("pyproject.toml", "engine_email/package.json", "engine_email/package-lock.json",
                "engine_email/outlook_bridge.mjs", "engine_email/outlook_dependencies.py"):
            require((self.source / name).is_file(), f"export lacks {name}")

    def pinned(self):
        """{canonical name: (name as written, version)}"""
        lines = (line.split("#", 1)[0].strip() for line in self.pins.read_text().splitlines())
        pairs = [line.split("==") for line in lines if line]
        return {canonical(name): (name, version) for name, version in pairs}

    def lock_wheels(self, wheelhouse):
        """The text of requirements.lock: exactly one downloaded wheel for every pin, and none besides."""
        wheels, pins, blocks = list(wheelhouse.glob("*.whl")), self.pinned(), []
        for key, (name, version) in sorted(pins.items()):
            found = [wheel for wheel in wheels if canonical(wheel.name.split("-")[0]) == key]
            require(len(found) == 1 and found[0].name.split("-")[1] == version,
                f"{name}=={version}: expected exactly one matching wheel, found {[wheel.name for wheel in found]}")
            blocks.append(f"{name}=={version} \\\n    --hash=sha256:{sha256_file(found[0])}\n")
        require(len(wheels) == len(pins), "wheelhouse holds wheels beyond the pins")
        return "".join(blocks)

    def python_environment(self):
        venv, wheelhouse, wheels = (self.out / name for name in ("email-engine-venv", "wheelhouse", "wheels"))
        self.run("venv", [self.python, "-m", "venv", venv])
        self.vpython = venv / "bin" / "python"
        self.pip("pip-download-pins", "download", "--no-deps", "--only-binary=:all:", "--dest", wheelhouse, "-r", self.pins)
        self.lock = self.out / "requirements.lock"
        self.lock.write_text(self.lock_wheels(wheelhouse))
        require(self.expect_lock is None or self.expect_lock.read_text() == self.lock.read_text(),
            "produced requirements.lock differs from --expect-lock")
        self.pip("pip-install-hashed-third-party", "install", "--no-index", "--find-links", wheelhouse, "--require-hashes",
            "--no-deps", "-r", self.lock)
        wheels.mkdir()
        # Built from a copy: the build writes into its source tree.
        copy = shutil.copytree(self.source, self.build / "email-engine", symlinks=True)
        log = self.pip("pip-wheel-engine", "wheel", "-v", "--no-deps", "--wheel-dir", wheels, copy,
            env={**self.env, "SOURCE_DATE_EPOCH": str(self.commit_time)})
        built = sorted(path.name for path in wheels.glob("*.whl"))
        require(built == [ENGINE_WHEEL], f"building produced {built}")
        self.wheel = wheels / ENGINE_WHEEL
        used = re.findall(r"Successfully installed ([^\n]*setuptools[^\n]*)", log.read_text(errors="replace"))
        self.build_requires = used[-1] if used else "see logs/ pip-wheel-engine"
        self.pip("pip-install-engine-wheel", "install", "--no-index", "--no-deps", self.wheel)
        self.pip("pip-list", "list", "--format=json")
        self.pip("pip-check-metadata", "check")
        self.site = Path(self.capture([self.vpython, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]))
        self.installed_engine = self.site / "engine_email"

    def node_dependencies(self):
        env = {**self.node_env, "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1"}
        self.npm_registry = self.capture([self.npm, "config", "get", "registry"], env=env)
        self.run("npm-ci-installed-engine_email", [self.npm, *NPM_ARGS], cwd=self.installed_engine, env=env)

    def inspect(self):
        """Facts about the installation for the receipt; every difference from the export, the pins or the lock is an error."""
        installed, exported, problems = self.installed_engine, self.source / "engine_email", []

        def expect(condition, problem):
            if not condition:
                problems.append(problem)

        def files(directory):
            return sorted(path for path in directory.iterdir() if path.is_file())

        for path in files(exported):
            if path.suffix in CODE or path.name in MANIFESTS:
                copy = installed / path.name
                expect(copy.is_file() and sha256_file(copy) == sha256_file(path),
                    f"installed engine_email/{path.name} differs from the export")
        for path in files(installed):
            expect(path.suffix not in CODE or (exported / path.name).is_file(),
                f"installed engine_email/{path.name} is not in the export")

        modules, key = installed / "node_modules", f"node_modules/{CLIENT}"
        client = modules / CLIENT
        package = load(client / "package.json")
        expect((package.get("name"), package.get("version")) == (CLIENT, CLIENT_VERSION),
            f"installed {CLIENT} is not {CLIENT_VERSION}")
        locked = load(installed / "package-lock.json")["packages"][key]
        packages = load(modules / ".package-lock.json")["packages"]
        for field in ("version", "resolved", "integrity"):
            expect(packages.get(key, {}).get(field) == locked.get(field),
                f"node_modules/.package-lock.json {field} differs from package-lock.json")
        exports = package.get("exports", {}).get(".", {})
        targets = {name: package.get(name) for name in ("main", "types")}
        if isinstance(exports, dict):
            targets.update({f"exports['.'].{name}": exports.get(name) for name in ("import", "require", "default")})
        for name, target in targets.items():
            expect(not isinstance(target, str) or (client / target).is_file(), f"{CLIENT} {name} target {target} is missing")

        distributions = {}
        for info in self.site.glob("*.dist-info"):
            lines = (info / "METADATA").read_text().splitlines()[:12]
            fields = dict(line.split(": ", 1) for line in lines if ": " in line)
            distributions[canonical(fields["Name"])] = fields["Version"]
        pins = self.pinned()
        for name, (_, version) in pins.items():
            expect(distributions.get(name) == version, f"{name}: installed {distributions.get(name)} != pinned {version}")
        extra = sorted(distributions.keys() - pins.keys() - {"qorqut_engine_email", "pip"})
        expect(not extra, f"unpinned distributions installed: {extra}")
        require(not problems, "inspection failed: " + "; ".join(problems))
        return {"bridge_beside_node_modules": (installed / "outlook_bridge.mjs").is_file() and modules.is_dir(),
            "node_modules_is_real_directory": not modules.is_symlink(),
            "playwright_core": {**{name: package.get(name) for name in ("name", "version", "engines")}, "has_install_scripts":
                not package.get("scripts", {}).keys().isdisjoint({"preinstall", "install", "postinstall"})},
            "declared_dependency": load(installed / "package.json")["dependencies"], "node_modules_packages": sorted(packages),
            "lock_integrity": locked.get("integrity"), "playwright_core_exports": exports, "distributions": distributions}

    def write_records(self, facts):
        installed = self.installed_engine
        bridge, modules = installed / "outlook_bridge.mjs", installed / "node_modules"
        engine_lines = manifest_lines(installed, ("node_modules", "__pycache__"))
        node_lines = manifest_lines(modules)
        links = sorted(f"{path.relative_to(self.out).as_posix()} -> {os.readlink(path)}"
            for directory, names, files in os.walk(self.out) for path in (Path(directory, name) for name in (*names, *files))
            if path.is_symlink())
        source = {
            "format": 1, "artifact": "email-engine-prepared",
            "source": {"repository": str(self.repo), "subdirectory": SUBDIRECTORY,
                "branch": "v1.3/paper-delivery-engine-stage-20261030", "commit": self.commit, "tree": self.tree,
                "parent": self.parent, "subject": self.commit_subject, "committed_at_epoch": self.commit_time,
                "archive_sha256": self.archive_sha256, "export": "src/email-engine",
                "export_tree_sha256": tree_digest(self.source_files), "exported_files": len(self.source_files)},
            "python_pins": {"input": str(self.pins), "input_sha256": sha256_file(self.pins),
                "requirements_lock": self.lock.name, "requirements_lock_sha256": sha256_file(self.lock)},
            "node_pin": {"package_lock": "engine_email/package-lock.json", "lock_integrity": facts["lock_integrity"],
                "package_lock_sha256": sha256_file(installed / "package-lock.json"),
                "package_json_sha256": sha256_file(installed / "package.json")}}
        receipt = {
            "format": 1, "state": "prepared-not-configured-not-tested",
            "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "build_prefix": str(self.out),
            "tools": {"python": self.capture([self.vpython, "--version"]), "python_executable": str(self.python),
                "pip": self.capture([self.vpython, "-m", "pip", "--version"]).split(" from ")[0],
                "engine_build_requires_installed": self.build_requires, "node": self.node_version, "node_path": str(self.node),
                "node_sha256": sha256_file(self.node.resolve()), "npm": self.npm_version, "npm_registry": self.npm_registry,
                "source_date_epoch": self.commit_time},
            "npm_command": " ".join((str(self.npm), *NPM_ARGS)),
            "npm_environment": {"PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1", "PATH_first_entry": str(self.node_dir)},
            "engine_wheel": {"file": f"wheels/{self.wheel.name}", "sha256": sha256_file(self.wheel)},
            "third_party_wheels": {path.name: sha256_file(path) for path in (self.out / "wheelhouse").glob("*.whl")},
            "installed": {"site_packages": str(self.site), "engine_email": str(installed), "bridge": str(bridge),
                "node_modules": str(modules), "engine_email_tree_sha256": tree_digest(engine_lines),
                "engine_email_files": len(engine_lines), "node_modules_tree_sha256": tree_digest(node_lines),
                "node_modules_files": len(node_lines)},
            "inspection": facts, "commands": self.commands,
            "not_run": ["tests", "linters/typechecks",
                "engine_email.outlook_dependencies check or stage (starts Node on the bridge)",
                "any import or start of engine code", "service, systemd or migration steps",
                "browser/CDP/provider/network health checks", "reads of /opt or any live data/config"],
            "operator_offline_dependency_check_not_run": f"PYTHONDONTWRITEBYTECODE=1 PATH={self.node_dir}:$PATH {self.vpython} "
                f"-m engine_email.outlook_dependencies check --bridge {bridge} --node {self.node} --require"}
        for name, text in (("INSTALLED-ENGINE-EMAIL.sha256", text_of(engine_lines)), ("NODE-MODULES.sha256", text_of(node_lines)),
                ("SYMLINKS.txt", text_of(links)), *((name, json.dumps(value, indent=2, sort_keys=True) + "\n")
                    for name, value in (("SOURCE-MANIFEST.json", source), ("BUILD-RECEIPT.json", receipt)))):
            (self.out / name).write_text(text)

    def finish(self):
        for directory in (self.build, self.tmp):
            shutil.rmtree(directory)
        lines = [line for line in manifest_lines(self.out) if not line.endswith("/SHA256SUMS")]
        (self.out / "SHA256SUMS").write_text(text_of(lines))
        return len(lines)

    def prepare(self):
        """Returns the number of files listed in SHA256SUMS."""
        self.preflight()
        self.export_source()
        self.python_environment()
        self.node_dependencies()
        self.write_records(self.inspect())
        return self.finish()


def main(argv=None):
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--node", default=str(Path.home() / ".nvm/versions/node" / NODE_VERSION / "bin/node"))
    parser.add_argument("--python", default="/usr/bin/python3.12")
    parser.add_argument("--pins", type=Path, default=here / "python-pins.txt")
    parser.add_argument("--expect-lock", type=Path, default=here / "requirements.lock",
        help="fail unless the produced requirements.lock is byte-identical to this recorded lock")
    args = parser.parse_args(argv)
    try:
        count = Preparer(args).prepare()
    except PrepareError as error:
        print(json.dumps({"prepared": False, "error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps({"prepared": True, "output": str(args.output), "commit": args.commit, "hashed_files": count}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
