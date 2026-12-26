from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
from typing import Any

from qorqut_operations.contracts import canonical_hash, freeze, plain
from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError
from .authority import AuthorityError

LOGGER = logging.getLogger(__name__)


def _invalid(message):
    return AuthorityError("snapshot_invalid", message)


def _stream_digest(stream):
    value = hashlib.sha256()
    while block := stream.read(1 << 20):
        value.update(block)
    return value.hexdigest()


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return _stream_digest(stream)


def _relative(value: str) -> PurePosixPath:
    if not isinstance(value, str):
        raise _invalid("Snapshot paths must be strings.")
    path = PurePosixPath(value)
    if value in ("", ".") or set(value) & {"\\", "\0"} or path.is_absolute() or ".." in path.parts or str(path) != value:
        raise _invalid("Snapshot contains an invalid relative path.")
    return path


def _is_count(value, limit=float("inf")):
    return type(value) is int and 0 <= value <= limit


@dataclass(frozen=True)
class SourceManifest:
    data: Any

    def __post_init__(self):
        data = plain(self.data)
        if not (isinstance(data, dict) and type(data.get("schema_version")) is int and data["schema_version"] == 1
                and data.get("importer_version") == "1"
                and isinstance(data.get("source_root"), str) and Path(data["source_root"]).is_absolute()
                and isinstance(data.get("files"), list) and isinstance(data.get("projects"), list)):
            raise _invalid("Unsupported source manifest.")
        names, slugs = set(), set()
        for item in data["files"]:
            if not isinstance(item, dict):
                raise _invalid("Source manifest entries must be objects.")
            name, digest = str(_relative(item.get("path"))), item.get("sha256")
            if not (name not in names and _is_count(item.get("size")) and _is_count(item.get("mode"), 0o777)
                    and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)):
                raise _invalid("Invalid or duplicate source manifest entry.")
            names.add(name)
        for project in data["projects"]:
            if not isinstance(project, dict) or not isinstance(slug := project.get("slug"), str):
                raise _invalid("Invalid project discovery metadata.")
            if _relative(project.get("root")).parts != ("projects", slug) or slug in slugs:
                raise _invalid("Duplicate or invalid project discovery metadata.")
            slugs.add(slug)
        data["files"].sort(key=lambda item: item["path"])
        object.__setattr__(self, "data", freeze(data))

    @property
    def fingerprint(self) -> str:
        return canonical_hash(self.data)

    @property
    def root(self) -> Path:
        return Path(self.data["source_root"])

    def to_dict(self) -> dict:
        return plain(self.data)


def verify_snapshot(snapshot: str | Path) -> SourceManifest:
    snapshot = Path(snapshot)
    saved, archive = snapshot / "manifest.json", snapshot / "sources.tar"
    try:
        if snapshot.is_symlink() or saved.is_symlink():
            raise ValueError
        manifest = SourceManifest(json.loads(saved.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _invalid("The saved source manifest is invalid.") from exc
    if archive.is_symlink():
        raise _invalid("Snapshot archive cannot be a symbolic link.")
    missing = {item["path"]: item for item in manifest.data["files"]}
    try:
        with tarfile.open(archive, mode="r:") as source:
            for member in source:
                entry = missing.pop(str(_relative(member.name)), None)
                if entry is None or not member.isfile() or (member.size, member.mode) != (entry["size"], entry["mode"]):
                    raise _invalid("Snapshot entries do not match the source manifest.")
                if _stream_digest(source.extractfile(member)) != entry["sha256"]:
                    raise _invalid("Snapshot content does not match its source hash.")
    except (tarfile.TarError, OSError) as exc:
        raise _invalid("Snapshot archive cannot be verified.") from exc
    if missing:
        raise _invalid("Snapshot is missing source files.")
    return manifest


def _fsync_directory(path):
    private_files.fsync_directory(path)


def folder_modes(folders, files):
    """``{path: mode}`` of the recorded folders; each must be a parent of one of ``files``, else ``ValueError``."""
    parents = {str(parent) for name in files for parent in PurePosixPath(name).parents if parent.parts}
    modes = {}
    for item in folders:
        path, mode = item["path"], item["mode"]
        if path not in parents or path in modes or not _is_count(mode, 0o777):
            raise ValueError("A recorded folder is not valid")
        modes[path] = mode
    return modes


def set_folder_modes(root, modes):
    """Returns the folders that did not take their mode and stay private; that is no failure of a restore."""
    kept = []
    # Deepest first: a parent that loses its search right would hide its children.
    for path in sorted(modes, key=lambda name: -name.count("/")):
        try:
            private_files.set_private(root / path, mode=modes[path])
        except (OSError, PrivateFileError):
            kept.append(path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace"))
    if kept:
        LOGGER.warning("restore_folders_kept_private count=%d", len(kept))
    return sorted(kept)


def restore_snapshot(snapshot: str | Path, destination: str | Path) -> SourceManifest:
    snapshot, destination = Path(snapshot), Path(destination).absolute()
    manifest = verify_snapshot(snapshot)
    if destination.is_symlink() or destination.exists() and any(destination.iterdir()):
        raise AuthorityError("restore_not_empty", "Restore requires an empty separate directory.")
    private_files.make_private_folders(destination)
    with tarfile.open(snapshot / "sources.tar", mode="r:") as archive:
        for member in archive:
            target = destination / _relative(member.name)
            if not target.resolve().is_relative_to(destination.resolve()):
                raise _invalid("Restore path escapes its destination.")
            private_files.make_private_folders(target.parent)
            with os.fdopen(private_files.create_file(target.parent, target.name), "wb") as output:
                shutil.copyfileobj(archive.extractfile(member), output)
                output.flush()
                os.fsync(output.fileno())
            private_files.set_private(target, mode=member.mode & 0o777)
    if any(_digest(destination / entry["path"]) != entry["sha256"] for entry in manifest.data["files"]):
        raise _invalid("Restored file does not match the source snapshot.")
    return manifest
