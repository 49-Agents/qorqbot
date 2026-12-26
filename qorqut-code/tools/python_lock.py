#!/usr/bin/env python3
"""Write the two locks of third-party Python packages, and read one for a platform.

    python3 qorqut-code/tools/python_lock.py                      # what a changed pyproject.toml needs; the rest stays
    python3 qorqut-code/tools/python_lock.py --upgrade pillow     # also take the newest allowed version of a package

``qorqut-code/app/requirements.txt`` is what every installation runs. ``qorqut-code/tools/requirements.txt`` is what builds
and tests it. Each names every package with its exact version and the SHA-256 of each file of it, for Linux, macOS and
Windows, and both make pip refuse any other file and any package that would run its own code while it is installed.
They are called ``requirements.txt`` because GitHub's vulnerability alerts read a Python lock under that name only.

A version is taken only when it has been public for a week (``WEEK``): most malicious releases
are found and removed within days.
"""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
from venv import EnvBuilder

try:                                                   # packaging itself, or pip's own copy of it
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name

WEEK = timedelta(days=7)
RUNTIME_LOCK, TOOLS_LOCK = "qorqut-code/app/requirements.txt", "qorqut-code/tools/requirements.txt"
SOURCES = ("qorqut-agentic", "qorqut-system", "dependencies/document-history", "qorqut-code/app", "qorqut-code/qorqut-operations",
           "qorqut-code/qorqut-context", "services/email-engine")
# Beside each pyproject.toml's build requirements: prepare-local.py reads requirements with packaging, and the tests of the
# macOS adapters run on every system with psutil.
TOOLS = ("wheel", "packaging", "psutil>=7,<8")
OPTIONS = "--require-hashes\n--only-binary :all:\n"
# The program that works the locks out, itself held to one version: its files for Linux x86-64, macOS arm64 and Windows x86-64.
UV = "uv==0.13.15"
UV_HASHES = ("58264a947daa2a6da71cd7d63542c0cb3369e70aec905fa13d936d7c67c93b28",
             "ad07db18d9b73584fdd080232756121175c8444f09a1c2198c5652f5ff28a796",
             "6183584b554ee33119f58fde4fb7b30bbabc31515a8b4f6bcc7933dc9810c97b")


def declared(root):
    """``(runtime, build)``: the third-party requirements of every first-party ``pyproject.toml``, as written there."""
    runtime, build = set(), set()
    folders = [root / name for name in SOURCES] + sorted((root / "qorqut-code/extensions").glob("*/code"))
    for folder in folders:
        if not (folder / "pyproject.toml").is_file():
            continue
        data = tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))
        project = data["project"]
        runtime.update(project.get("dependencies", ()))
        for extra in project.get("optional-dependencies", {}).values():
            runtime.update(extra)
        build.update(data["build-system"]["requires"])
    third_party = lambda rows: sorted(row for row in rows if not canonicalize_name(Requirement(row).name).startswith("qorqut-"))
    return third_party(runtime), third_party(build)


def entries(text):
    """``[(Requirement, [hash, ...])]`` of a lock's text."""
    found = []
    for line in re.sub(r"\\\n", " ", text).splitlines():
        line = line.split(" #")[0].strip()
        if line and not line.startswith(("#", "--")):
            requirement, *hashes = line.split(" --hash=")
            found.append((Requirement(requirement.strip()), [item.strip() for item in hashes]))
    return found


def for_platform(text, system, machine):
    """The lock's text for one platform, without the conditions: for a build that runs on another system than its target."""
    names = {"darwin": ("Darwin", "posix"), "linux": ("Linux", "posix"), "win32": ("Windows", "nt")}[system]
    environment = {"sys_platform": system, "platform_system": names[0], "os_name": names[1], "platform_machine": machine,
                   "python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
                   "platform_python_implementation": "CPython"}
    lines = [f"{item.name}{item.specifier} " + " ".join("--hash=" + value for value in hashes)
             for item, hashes in entries(text) if item.marker is None or item.marker.evaluate(environment)]
    return OPTIONS + "\n".join(lines) + "\n"


def compile_lock(uv, root, requirements, name, *, upgrade=(), constraint=None):
    title = "what every installation runs" if constraint is None else "what builds and tests Qorqbot"
    before = datetime.now(timezone.utc) - WEEK
    command = [uv, "pip", "compile", "-", "--universal", "--python-version", "3.12", "--generate-hashes", "--only-binary", ":all:",
               "--no-config", "--no-header", "--quiet", "--exclude-newer", before.strftime("%Y-%m-%dT%H:%M:%SZ"), "--output-file", name]
    command += [part for name in upgrade for part in ("--upgrade-package", name)]
    command += ["--constraint", constraint] if constraint else []
    subprocess.run([str(part) for part in command], cwd=root, input="\n".join(requirements) + "\n", text=True,
                   check=True, stdout=subprocess.DEVNULL)
    output = root / name
    body = "".join(line for line in output.read_text(encoding="utf-8").splitlines(True)
                   if not line.startswith(("--require-hashes", "--only-binary", "# Written by", "# Third-party")))
    output.write_text(f"# Third-party Python packages: {title}.\n# Written by qorqut-code/tools/python_lock.py. Do not edit.\n"
                      + OPTIONS + body.lstrip("\n"), encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the locks of third-party Python packages.")
    parser.add_argument("--upgrade", nargs="+", default=[], metavar="NAME", help="take the newest version of these that has been "
                        "public for a week and that every pyproject.toml allows")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    runtime, build = declared(args.root)
    with tempfile.TemporaryDirectory(prefix="qorqbot-lock-") as work:
        builder = EnvBuilder(with_pip=True)
        builder.create(work)
        programs = Path(builder.ensure_directories(work).bin_path)
        wanted = Path(work) / "uv.txt"
        wanted.write_text(OPTIONS + UV + "".join(f" --hash=sha256:{value}" for value in UV_HASHES) + "\n")
        subprocess.run([programs / "python", "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", wanted], check=True)
        compile_lock(programs / "uv", args.root, runtime, RUNTIME_LOCK, upgrade=args.upgrade)
        compile_lock(programs / "uv", args.root, [*build, *TOOLS], TOOLS_LOCK, upgrade=args.upgrade, constraint=RUNTIME_LOCK)


if __name__ == "__main__":
    main()
