from __future__ import annotations

import base64
import csv
from email.parser import BytesParser
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import tarfile
import zipfile

LIMIT = 1024 ** 3  # bytes unpacked
SHA256 = re.compile(r"^[a-f0-9]{64}$")
BUNDLE_PLATFORM = re.compile(r"^(?:any|(?:linux|mac)-[a-z0-9_]+)$")  # ``any`` or platform and processor
HEADER = "BUNDLE.json"
FORMAT = 2
TESTS = "tests"
DEPS = "deps"
BUNDLE_KEYS = frozenset({"format", "id", "version", "platform", "files"})
# Stored as 0o755 when any execute bit is set, else 0o644.
EXECUTABLE = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


def canonical_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def plain(path):
    path = Path(path).absolute()
    if ".." in path.parts or any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("Installation paths may not cross symlinks")
    return path


def relative(name):
    """``name`` as a relative path that cannot leave its folder under POSIX or Windows rules, else ``ValueError``."""
    path, windows = PurePosixPath(name), PureWindowsPath(name)
    if (not name or "\\" in name or ":" in name or path.is_absolute() or windows.is_absolute() or windows.anchor
            # Windows drops a trailing dot or space.
            or any(part in ("", ".", "..") or part.endswith((".", " ")) for part in name.split("/"))
            or any(ord(char) < 32 for char in name) or len(name) > 4096):
        raise ValueError("Unsafe archive path")
    return path


def index_members(members, directories=()):
    """Members by safe unique name: regular files and the named directories only."""
    indexed = {}
    for member in members:
        name = member.name.rstrip("/") if member.isdir() else member.name
        relative(name)
        if name in indexed or not (member.isfile() or member.isdir() and name in directories):
            raise ValueError("Duplicate, linked or special archive member")
        indexed[name] = member
    return indexed


def extract(tar, indexed, destination):
    """Write the files of ``indexed`` under ``destination``; each target must be new."""
    destination = plain(destination)
    inside = destination.resolve()
    for name, member in indexed.items():
        if member.isdir():
            continue
        target = destination / relative(name)  # judged again where it is written
        if not target.resolve().is_relative_to(inside):
            raise ValueError("Unsafe archive path")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as output, tar.extractfile(member) as source:
            while chunk := source.read(1024 * 1024):
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())


def _launchers(text):
    import configparser
    entries = configparser.ConfigParser()
    entries.optionxform = str
    entries.read_string(text)
    scripts = {}
    for section in ("console_scripts", "gui_scripts"):
        for name, value in entries.items(section) if entries.has_section(section) else ():
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name) or name in scripts:
                raise ValueError("Unsafe or duplicate wheel launcher name")
            scripts[name] = value
    return scripts


def inspect_wheel(path):
    path = Path(path)
    with zipfile.ZipFile(path) as wheel:
        members = wheel.infolist()
        if len(members) > 50000 or sum(member.file_size for member in members) > LIMIT:
            raise ValueError("Wheel exceeds verification limits")
        names = set()
        for member in members:
            name = member.filename.rstrip("/") if member.is_dir() else member.filename
            relative(name)
            kind = stat.S_IFMT(member.external_attr >> 16)
            if name in names or kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError("Duplicate or linked wheel member")
            names.add(name)
            if any(part.endswith(".data") for part in PurePosixPath(name).parts):
                raise ValueError("Relocated wheel files are not supported in connector bundles")
        identities = [name for name in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", name)]
        if len(identities) != 1:
            raise ValueError("Wheel must have exactly one metadata identity")
        prefix = identities[0].rsplit("/", 1)[0]
        record = prefix + "/RECORD"
        if record not in names or prefix + "/WHEEL" not in names:
            raise ValueError("Wheel metadata or RECORD is missing")
        if wheel.getinfo(identities[0]).file_size > 4 << 20 or wheel.getinfo(record).file_size > 16 << 20:
            raise ValueError("Oversized wheel metadata")
        raw_metadata = wheel.read(identities[0])
        launchers = prefix + "/entry_points.txt"
        scripts = _launchers(wheel.read(launchers).decode()) if launchers in names else {}
        metadata = BytesParser().parsebytes(raw_metadata)
        name, version = metadata.get("Name"), metadata.get("Version")
        if not name or not version or any(len(metadata.get_all(key, [])) != 1 for key in ("Name", "Version")):
            raise ValueError("Invalid wheel name/version")
        parts = path.name[:-4].split("-")
        if len(parts) not in (5, 6) or canonical_name(parts[0]) != canonical_name(name) or parts[1] != version:
            raise ValueError("Wheel filename and metadata identity differ")
        if prefix != f"{parts[0]}-{version}.dist-info":
            raise ValueError("Wheel metadata directory identity differs")
        rows = {}
        for row in csv.reader(io.StringIO(wheel.read(record).decode())):
            if len(row) != 3 or row[0] in rows:
                raise ValueError("Invalid or duplicate wheel RECORD row")
            relative(row[0])
            rows[row[0]] = row[1:]
        files = {member.filename for member in members if not member.is_dir()}
        if set(rows) != files:
            raise ValueError("Wheel RECORD does not cover its exact files")
        for listed, (hashed, size) in rows.items():
            if listed == record:
                if hashed or size:
                    raise ValueError("Wheel RECORD cannot hash itself")
                continue
            raw = wheel.read(listed)
            digest = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
            if hashed != digest or size != str(len(raw)):
                raise ValueError("Wheel RECORD checksum mismatch")
        return {"filename": path.name, "name": canonical_name(name), "version": version, "files": sorted(files),
                "scripts": scripts, "requires": metadata.get_all("Requires-Dist", []),
                "requires_python": metadata.get("Requires-Python")}


def platform_specific(wheel_filename):
    return wheel_filename[:-4].split("-")[-1] != "any"


def folder_files(folder, leave_out=None):
    """``{path: sha256}`` of an extension folder, paths relative to its parent, without ``tests`` parts and what
    ``leave_out(parts)`` names; links and special files are refused."""
    folder = Path(folder)
    files = {}
    for path in sorted(folder.rglob("*")):
        inside = path.relative_to(folder)
        if TESTS in inside.parts or leave_out is not None and leave_out(inside.parts):
            continue
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"The extension folder holds {inside.as_posix()}, which is not a plain file or folder.")
        if path.is_file():
            files[f"{folder.name}/{inside.as_posix()}"] = checksum(path)
    return files


def folder_digest(files, extension_id):
    """The digest of the released folder, without the dependency wheels."""
    deps = f"{extension_id}/{DEPS}/"
    lines = "".join(f"{sha}  {name}\n" for name, sha in sorted(files.items()) if not name.startswith(deps))
    return hashlib.sha256(lines.encode()).hexdigest()


def bundle_header(value):
    """``value`` as a format 2 ``BUNDLE.json``, or ``ValueError`` with the first problem."""
    from qorqut.extension_contract import VERSION
    from qorqut.extensions import EXTENSION_ID

    def require(condition, problem):
        if not condition:
            raise ValueError(f"{HEADER} {problem}")

    require(isinstance(value, dict) and set(value) == BUNDLE_KEYS,
            f"must have exactly the fields {', '.join(sorted(BUNDLE_KEYS))}.")
    require(type(value["format"]) is int and value["format"] == FORMAT, f"must have format {FORMAT}.")
    require(isinstance(value["id"], str) and EXTENSION_ID.fullmatch(value["id"]),
            "has an id that is not an extension id.")
    require(isinstance(value["version"], str) and VERSION.fullmatch(value["version"]),
            "has a version that is not three numbers separated by dots.")
    require(isinstance(value["platform"], str) and BUNDLE_PLATFORM.fullmatch(value["platform"]),
            "must name the platform any, or a platform and processor such as linux-x86_64.")
    require(isinstance(value["files"], dict) and value["files"], "must list the files of the bundle.")
    for name, sha in value["files"].items():
        try:
            parts = relative(name).parts
        except ValueError:
            raise ValueError(f"{HEADER} lists the unsafe path {name!r}.") from None
        require(parts[0] == value["id"] and len(parts) >= 2,
                f"lists {name!r}, which is not inside the folder {value['id']}/.")
        require(TESTS not in parts, f"lists {name!r}, which is inside a tests folder.")
        require(isinstance(sha, str) and SHA256.fullmatch(sha), f"has no sha256 for {name!r}.")
    return value


def _require_distinct(names):
    """Refuse names one file system would hold as one path: equal but for case, or a file that is also a folder."""
    folded = {}
    for name in sorted(names):
        if (other := folded.setdefault(name.casefold(), name)) != name:
            raise ValueError(f"The bundle holds both {other} and {name}, which differ only by case.")
    for name in sorted(names):
        for parent in list(PurePosixPath(name).parents)[:-1]:
            if file := folded.get(parent.as_posix().casefold()):
                raise ValueError(f"The bundle holds {file} as a file and also {name} inside it.")


def unpack(archive, destination):
    """Check a format 2 bundle and write it under ``destination`` (new or empty); returns ``BUNDLE.json``. Raises
    ``ValueError`` or ``tarfile.TarError`` before anything is written."""
    with tarfile.open(archive, mode="r:gz") as tar:
        members = tar.getmembers()
        if sum(member.size for member in members) > LIMIT:
            raise ValueError("Extension bundle exceeds extraction limits")
        try:
            indexed = index_members(members)
        except ValueError:
            raise ValueError("The bundle holds a link, a special file, a duplicate or an unsafe path.") from None
        if tested := sorted(name for name in indexed if TESTS in PurePosixPath(name).parts):
            raise ValueError(f"The bundle holds {tested[0]}, which is inside a tests folder.")
        _require_distinct(indexed)
        if HEADER not in indexed:
            raise ValueError(f"The bundle has no {HEADER}.")
        try:
            value = json.loads(tar.extractfile(indexed[HEADER]).read(), object_pairs_hook=unique_object)
        except ValueError:
            raise ValueError(f"{HEADER} is not valid JSON.") from None
        listed, held = set(bundle_header(value)["files"]), set(indexed) - {HEADER}
        if held - listed:
            raise ValueError(f"The bundle holds {min(held - listed)}, which {HEADER} does not list.")
        if listed - held:
            raise ValueError(f"The bundle lacks {min(listed - held)}, which {HEADER} lists.")
        for name in sorted(listed):
            with tar.extractfile(indexed[name]) as body:
                if hashlib.file_digest(body, "sha256").hexdigest() != value["files"][name]:
                    raise ValueError(f"The checksum of {name} differs from {HEADER}.")
        destination = plain(destination)
        if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
            raise ValueError("A bundle is unpacked only into a new or empty folder.")
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        extract(tar, indexed, destination)
        for name, member in indexed.items():
            if member.mode & EXECUTABLE:
                target = destination / name
                target.chmod(target.stat().st_mode | stat.S_IXUSR)
        return value


def _deps_findings(folder, value):
    deps, found, wheels = folder / DEPS, [], []
    for path in sorted(deps.rglob("*")) if deps.exists() else ():
        inside = path.relative_to(folder).as_posix()
        if path.is_dir():
            found.append(f"{DEPS}/ may hold only wheel files, not the folder {inside}.")
        elif path.parent != deps or path.suffix != ".whl":
            found.append(f"{DEPS}/ may hold only wheel files, not {inside}.")
        else:
            try:
                wheels.append(inspect_wheel(path))
            except (ValueError, zipfile.BadZipFile, UnicodeDecodeError) as error:
                found.append(f"The wheel {path.name} is not a valid wheel: {error}.")
    if len({wheel["name"] for wheel in wheels}) != len(wheels):
        found.append(f"{DEPS}/ holds two wheels of one distribution.")
    specific = any(platform_specific(wheel["filename"]) for wheel in wheels)
    if value["platform"] == "any" and specific:
        found.append("The bundle is for any platform but holds a wheel built for one platform.")
    if value["platform"] != "any" and not specific:
        found.append(f"The bundle is for {value['platform']} but every wheel in it works on any platform.")
    return found


def check_bundle(archive):
    """Every way a format 2 bundle breaks the format or the contract, a sentence each; empty means it passes.
    The archive's folder must be writable."""
    from qorqut.extension_contract import ContractError, check_folder, load_manifest
    from qorqut_system import private_files

    # Beside the archive: the macOS temporary folder is behind a symlink, which unpack refuses.
    with private_files.temporary_folder(folder=Path(archive).absolute().parent,
                                        prefix=".extension-bundle-") as temporary:
        try:
            value = unpack(archive, temporary)
        except (OSError, ValueError, tarfile.TarError) as error:
            return [str(error)]
        folder = Path(temporary) / value["id"]
        found = list(check_folder(folder))
        if not found:
            try:
                version = load_manifest(folder).version
            except ContractError as error:
                found.append(str(error))
            else:
                if version != value["version"]:
                    found.append(f"{HEADER} has the version {value['version']} but the manifest has {version}.")
        return found + _deps_findings(folder, value)
