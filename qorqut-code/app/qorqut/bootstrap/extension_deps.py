"""Dependency wheels of a downloadable extension: judged against the running app, then made importable.

No fault of judging leaves these functions as an exception other than ``DepsError``: it becomes a sentence, so that a
start goes on and a change fails with it.
"""
from __future__ import annotations

from email.parser import BytesParser
import importlib.metadata
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tomllib
from types import SimpleNamespace
import zipfile

from qorqut.bootstrap.extension_bundle import DEPS, canonical_name, inspect_wheel, relative

LOGGER = logging.getLogger(__name__)
SITE = "site"
_NEW_SITE = ".site-new"
NOT_JUDGED = "Its dependency wheels cannot be judged: {}."
# Manifest platform word of each host, and of the system Qorqbot runs in there (WSL, and for now native Windows: Linux).
HOSTS = {"darwin": "mac", "wsl": "windows", "linux": "linux", "windows": "windows"}
RUNS_IN = {"linux": "linux", "mac": "mac", "windows": "linux"}
MARKERS = {"linux": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix"},
           "mac": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix"}}
MACHINES = {("linux", "arm64"): "aarch64"}
LINUX_NAMES = ("linux", "manylinux1", "manylinux2010", "manylinux2014")
LINUX_NUMBERED = re.compile(r"(?:manylinux|musllinux)_[0-9]+_[0-9]+")
MACOSX = re.compile(r"macosx_[0-9]+_[0-9]+_([a-z0-9_]+)")
MAC_KINDS = {"arm64": ("arm64", "universal2"),
             "x86_64": ("x86_64", "universal2", "intel", "fat64", "fat32", "fat3", "universal")}


class DepsError(ValueError):
    """The message is one sentence for the owner."""


def _rules():
    """The rules of ``packaging``, or of the copy pip carries; None without either."""
    try:
        from packaging import requirements, specifiers, tags, utils, version
    except ImportError:
        try:
            from pip._vendor.packaging import requirements, specifiers, tags, utils, version
        except ImportError:
            return None
    return SimpleNamespace(Requirement=requirements.Requirement, SpecifierSet=specifiers.SpecifierSet,
                           Version=version.Version, sys_tags=tags.sys_tags, parse_tag=tags.parse_tag,
                           parse_wheel_filename=utils.parse_wheel_filename)


def wheels(folder) -> list[Path]:
    deps = Path(folder) / DEPS
    return sorted(deps.glob("*.whl")) if deps.is_dir() else []


def site(folder) -> Path:
    return Path(folder) / DEPS / SITE


def is_site(entry) -> bool:
    path = Path(entry)
    return path.name == SITE and path.parent.name == DEPS


def environments(platform, platforms=()) -> list[dict]:
    """Marker values of the systems a bundle for ``platform`` runs in; for ``any`` one per manifest platform."""
    if platform == "any":
        words = dict.fromkeys(RUNS_IN[word] for word in (platforms or RUNS_IN) if word in RUNS_IN)
        return [dict(MARKERS[word]) for word in words]
    word, _, machine = platform.partition("-")
    return [{**MARKERS[word], "platform_machine": MACHINES.get((word, machine), machine)}]


def built_for(wheel_filename, platform) -> bool:
    """By the platform part of the file name alone; versions, Python and ABI tags are judged at the install."""
    word, _, machine = str(platform).partition("-")
    parts = str(wheel_filename)[:-4].split("-")[-1].split(".")
    if word == "any":
        return "any" in parts
    processor = MACHINES.get(("linux", machine), machine) if word == "linux" else machine

    def fits(part):
        if part == "any":
            return True
        if word == "linux" and part.endswith("_" + processor):
            named = part[:-len(processor) - 1]
            return named in LINUX_NAMES or bool(LINUX_NUMBERED.fullmatch(named))
        found = word == "mac" and MACOSX.fullmatch(part)
        return bool(found) and found[1] in MAC_KINDS.get(machine, (machine,))
    return any(map(fits, parts))


def _of_wheel(path, rules):
    found = inspect_wheel(path)
    return {**{key: found[key] for key in ("name", "version", "requires", "requires_python")}, "label": path.name,
            "tags": set(rules.parse_wheel_filename(path.name)[3])}


def _metadata(path):
    return BytesParser().parsebytes(path.read_bytes())


def _of_site(folder, rules):
    found = []
    for info in sorted(site(folder).glob("*.dist-info")):
        metadata, wheel = _metadata(info / "METADATA"), _metadata(info / "WHEEL")
        tags = {parsed for tag in wheel.get_all("Tag", []) for parsed in rules.parse_tag(tag.strip())}
        found.append({"name": canonical_name(metadata["Name"]), "version": metadata["Version"], "label": info.name,
                      "tags": tags, "requires": metadata.get_all("Requires-Dist", []),
                      "requires_python": metadata.get("Requires-Python")})
    return found


def code_requirements(folder) -> list[str]:
    path = Path(folder) / "code" / "pyproject.toml"
    if not path.is_file():
        return []
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise DepsError("Its code/pyproject.toml cannot be read.") from None
    found = (value.get("project") or {}).get("dependencies") or []
    if not isinstance(found, list) or not all(isinstance(item, str) for item in found):
        raise DepsError("Its code/pyproject.toml has dependencies that are not a list of requirements.")
    return found


def _app():
    """The distributions of the import path without any extension's ``deps/site``."""
    return importlib.metadata.distributions(path=[entry for entry in sys.path if not is_site(entry)])


def app_distributions() -> dict[str, str]:
    found = {}
    for distribution in _app():
        if name := distribution.metadata.get("Name"):
            found.setdefault(canonical_name(name), distribution.version)
    return found


def _app_requires(name) -> list[str]:
    for distribution in _app():
        if canonical_name(distribution.metadata.get("Name") or "") == name:
            return list(distribution.requires or [])
    return []


def held(folders) -> dict[str, list[tuple[str, str]]]:
    """``{distribution: [(version, extension id), ...]}`` of the unpacked sites; unreadable metadata is left out."""
    found = {}
    for folder in map(Path, folders):
        if not site(folder).is_dir():
            continue
        for info in sorted(site(folder).glob("*.dist-info")):
            try:
                metadata = _metadata(info / "METADATA")
                found.setdefault(canonical_name(metadata["Name"]), []).append((metadata["Version"], folder.name))
            except (OSError, TypeError, AttributeError):
                continue
    return found


def others(root, ext_id, counted) -> dict[str, list[tuple[str, str]]]:
    """``held`` of the installed extensions in ``counted`` other than ``ext_id``, in id order."""
    folders = sorted(Path(root).iterdir()) if Path(root).is_dir() else []
    counted = set(counted)
    return held(folder for folder in folders if folder.name != ext_id and folder.name in counted)


def _first_problem(described, requirements, app, rules, *, here=True, envs=({},), other=None) -> str | None:
    tags = set(rules.sys_tags()) if here else set()
    python = rules.Version(".".join(map(str, sys.version_info[:3])))
    given, requires = dict(app), {}
    for wheel in described:
        name, label, needs_python = wheel["name"], wheel["label"], wheel["requires_python"]
        if name in app:
            return f"the wheel {label} would replace {name}, which comes with Qorqbot"
        if name in given:
            return f"two wheels are of {name}"
        for version, ext_id in (other or {}).get(name, ()):
            if version != wheel["version"]:
                return (f"it brings {name} {wheel['version']}, and the extension {ext_id} brings {name} {version}; "
                        "one Qorqbot can hold only one version of it")
        if here and not wheel["tags"] & tags:
            return f"the wheel {label} is for another Python or another computer"
        if here and needs_python and not rules.SpecifierSet(needs_python).contains(python, prereleases=True):
            return f"the wheel {label} needs Python {needs_python}"
        given[name], requires[name] = wheel["version"], wheel["requires"]
    # (requirement, extra it was asked under); under an extra only what the extra adds counts.
    queue = [(raw, "") for raw in (*requirements, *(item for wheel in described for item in wheel["requires"]))]
    asked = set()
    for raw, extra in queue:  # grows while it is walked
        try:
            requirement = rules.Requirement(raw)
        except Exception:  # noqa: BLE001 - the error type differs between packaging's copies
            return f"the requirement {raw!r} cannot be read"
        marker = requirement.marker
        for env in envs:
            if extra and (marker is None or marker.evaluate({**env, "extra": ""})):
                continue
            if marker and not marker.evaluate({**env, "extra": extra}):
                continue
            name = canonical_name(requirement.name)
            version = given.get(name)
            if (requirement.url or version is None
                    or not requirement.specifier.contains(rules.Version(version), prereleases=True)):
                return f"it needs {raw}, which neither Qorqbot nor its wheels give"
            for wanted in sorted(requirement.extras):
                if (name, wanted) not in asked:
                    asked.add((name, wanted))
                    needed = requires[name] if name in requires else _app_requires(name)
                    queue += [(item, wanted) for item in needed]
    return None


def not_judged(error, what) -> str:
    LOGGER.warning("extension_dependencies_not_judged of=%s error=%s", what, error.__class__.__name__, exc_info=error)
    return NOT_JUDGED.format(error.__class__.__name__)


def _judged(requirements, describe, present, what, **judging) -> str | None:
    if not (requirements or present):
        return None
    try:
        rules = _rules()
        if rules is None:
            return "This Qorqbot has no way to check dependency requirements."
        try:
            described = describe(rules)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile) as error:
            return f"Its dependency wheels cannot be read: {error.__class__.__name__}."
        problem = _first_problem(described, requirements, app_distributions(), rules, **judging)
    except Exception as error:  # noqa: BLE001
        return not_judged(error, what)
    return None if problem is None else f"Its dependency wheels do not fit this Qorqbot: {problem}."


def findings(folder, *, installed=False, other=None) -> str | None:
    """Judge the wheels in ``deps/``, or with ``installed`` the unpacked ``deps/site/``; None when they fit."""
    what = Path(folder).name
    try:
        requirements = code_requirements(folder)
    except DepsError as error:
        return str(error)
    except Exception as error:  # noqa: BLE001
        return not_judged(error, what)
    if installed:
        return _judged(requirements, lambda rules: _of_site(folder, rules), site(folder).is_dir(), what, other=other)
    paths = wheels(folder)
    return _judged(requirements, lambda rules: [_of_wheel(path, rules) for path in paths], bool(paths), what,
                   other=other)


def judge(paths, requirements, *, platform="any", platforms=()) -> str | None:
    """For the bundle builder: tags and Python are judged at the install, markers for the target computers."""
    paths = [Path(path) for path in paths]
    return _judged(requirements, lambda rules: [_of_wheel(path, rules) for path in paths], bool(paths), "build",
                   here=False, envs=environments(platform, platforms))


def prepare(folder, *, other=None) -> None:
    """Judge, unpack into ``deps/site/`` and judge again; on ``DepsError`` no ``deps/site/`` is left. Repeatable."""
    if problem := findings(folder, other=other):
        raise DepsError(problem)
    found = wheels(folder)
    if not found:
        return
    target, building = site(folder), Path(folder) / DEPS / _NEW_SITE
    try:
        shutil.rmtree(building, ignore_errors=True)
        if target.exists():
            shutil.rmtree(target)
        unpack(found, building)
        os.rename(building, target)
    except DepsError:
        raise
    except Exception as error:  # noqa: BLE001
        shutil.rmtree(building, ignore_errors=True)
        LOGGER.warning("extension_dependencies_not_unpacked of=%s error=%s", Path(folder).name,
                       error.__class__.__name__, exc_info=error)
        raise DepsError(f"Its dependency wheels could not be unpacked: {error.__class__.__name__}.") from None
    if problem := findings(folder, installed=True, other=other):
        shutil.rmtree(target, ignore_errors=True)
        raise DepsError(problem)


def unpack(paths, target) -> None:
    """Unpack wheels into the new folder ``target``; on failure ``DepsError`` and ``target`` is gone."""
    target = Path(target)
    target.mkdir(mode=0o700)
    inside = target.resolve()
    try:
        for path in paths:
            unsafe = f"The wheel {Path(path).name} holds an unsafe name."
            with zipfile.ZipFile(path) as wheel:
                for member in wheel.infolist():
                    if member.is_dir():
                        continue
                    try:
                        relative(member.filename)
                    except ValueError:
                        raise DepsError(unsafe) from None
                    destination = target / member.filename
                    if not destination.resolve().is_relative_to(inside):
                        raise DepsError(unsafe)
                    if destination.exists():
                        raise DepsError(f"Its dependency wheels both hold {member.filename}.")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with wheel.open(member) as source, destination.open("xb") as output:
                        shutil.copyfileobj(source, output)
    except (OSError, zipfile.BadZipFile) as error:
        shutil.rmtree(target, ignore_errors=True)
        raise DepsError(f"Its dependency wheels could not be unpacked: {error.__class__.__name__}.") from None
    except DepsError:
        shutil.rmtree(target, ignore_errors=True)
        raise


def missing_site(folder) -> str | None:
    """Wheels without ``deps/site/``: the folder was put in place by hand or comes with the app."""
    if wheels(folder) and not site(folder).is_dir():
        return ("Its dependency wheels are not installed. Qorqbot installs them only when it installs the extension "
                "from the index.")
    return None
