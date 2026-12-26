#!/usr/bin/env python3
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import tomllib
from venv import EnvBuilder

try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name

WEEK = timedelta(days=7)  # a release must be this old before it is locked
RUNTIME_LOCK, TOOLS_LOCK = "qorqut-code/app/requirements.txt", "qorqut-code/tools/requirements.txt"
SOURCES = ("qorqut-agentic", "qorqut-system", "dependencies/document-history", "qorqut-code/app",
           "qorqut-code/qorqut-operations", "qorqut-code/qorqut-context", "services/email-engine")
# Needed by prepare-local.py and the tests, beside the build requirements.
TOOLS = ("wheel", "packaging", "psutil>=7,<8")
OPTIONS = "--require-hashes\n--only-binary :all:\n"
UV = "uv==0.13.15"
UV_HASHES = ("58264a947daa2a6da71cd7d63542c0cb3369e70aec905fa13d936d7c67c93b28",  # Linux x86-64
             "ad07db18d9b73584fdd080232756121175c8444f09a1c2198c5652f5ff28a796",  # macOS arm64
             "6183584b554ee33119f58fde4fb7b30bbabc31515a8b4f6bcc7933dc9810c97b")  # Windows x86-64


def declared(root):
    """(runtime, build): sorted third-party requirement strings of every first-party pyproject.toml."""
    runtime, build = set(), set()
    for folder in [*(root / name for name in SOURCES), *sorted((root / "qorqut-code/extensions").glob("*/code"))]:
        manifest = folder / "pyproject.toml"
        if manifest.is_file():
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            project = data["project"]
            runtime.update(project.get("dependencies", ()), *project.get("optional-dependencies", {}).values())
            build.update(data["build-system"]["requires"])
    return tuple(sorted(row for row in rows if not canonicalize_name(Requirement(row).name).startswith("qorqut-"))
                 for rows in (runtime, build))


def entries(text):
    """[(Requirement, [hash, ...])] of a lock's text."""
    lines = (line.split(" #")[0].strip() for line in text.replace("\\\n", " ").splitlines())
    split = (line.split(" --hash=") for line in lines if line and not line.startswith(("#", "--")))
    return [(Requirement(head.strip()), [value.strip() for value in hashes]) for head, *hashes in split]


def for_platform(text, system, machine):
    release, family = {"darwin": ("Darwin", "posix"), "linux": ("Linux", "posix"), "win32": ("Windows", "nt")}[system]
    environment = {"sys_platform": system, "platform_system": release, "os_name": family, "platform_machine": machine,
                   "python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
                   "platform_python_implementation": "CPython"}
    return OPTIONS + "\n".join(
        f"{item.name}{item.specifier} " + " ".join("--hash=" + value for value in hashes)
        for item, hashes in entries(text) if item.marker is None or item.marker.evaluate(environment)) + "\n"


def compile_lock(uv, root, requirements, name, *, upgrade=(), constraint=None):
    before = (datetime.now(timezone.utc) - WEEK).strftime("%Y-%m-%dT%H:%M:%SZ")
    command = [uv, "pip", "compile", "-", "--universal", "--python-version", "3.12", "--generate-hashes",
               "--only-binary", ":all:", "--no-config", "--no-header", "--quiet", "--exclude-newer", before,
               "--output-file", name]
    for package in upgrade:
        command += ["--upgrade-package", package]
    if constraint:
        command += ["--constraint", constraint]
    subprocess.run(list(map(str, command)), cwd=root, input="\n".join(requirements) + "\n", text=True, check=True,
                   stdout=subprocess.DEVNULL)
    output = root / name
    replaced = ("--require-hashes", "--only-binary", "# Written by", "# Third-party")
    body = "".join(line for line in output.read_text(encoding="utf-8").splitlines(True)
                   if not line.startswith(replaced))
    title = "what every installation runs" if constraint is None else "what builds and tests Qorqbot"
    output.write_text(f"# Third-party Python packages: {title}.\n"
                      "# Written by qorqut-code/tools/python_lock.py. Do not edit.\n"
                      + OPTIONS + body.lstrip("\n"), encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the locks of third-party Python packages.")
    parser.add_argument("--upgrade", nargs="+", default=[], metavar="NAME",
                        help="take the newest version of these that has been public for a week and that every "
                             "pyproject.toml allows")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    runtime, build = declared(args.root)
    with tempfile.TemporaryDirectory(prefix="qorqbot-lock-") as work:
        builder = EnvBuilder(with_pip=True)
        builder.create(work)
        programs = Path(builder.ensure_directories(work).bin_path)
        wanted = Path(work) / "uv.txt"
        wanted.write_text(OPTIONS + UV + "".join(f" --hash=sha256:{value}" for value in UV_HASHES) + "\n")
        subprocess.run([programs / "python", "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                        "-r", wanted], check=True)
        uv = programs / "uv"
        compile_lock(uv, args.root, runtime, RUNTIME_LOCK, upgrade=args.upgrade)
        compile_lock(uv, args.root, [*build, *TOOLS], TOOLS_LOCK, upgrade=args.upgrade, constraint=RUNTIME_LOCK)


if __name__ == "__main__":
    main()
