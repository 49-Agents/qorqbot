from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from threading import Lock
from types import MappingProxyType
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from qorqut import retired_operations
from qorqut_operations.contracts import DomainError, freeze
from qorqut_operations.storage.database import unit_memo
from qorqut_operations.storage.structured import parse_yaml
from qorqut_system import platform, private_files

SKILL_FILE_SUFFIXES = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".png", ".jpg", ".jpeg", ".webp"})
EXAMPLE_FILE_SUFFIXES = SKILL_FILE_SUFFIXES | {".html", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py", ".svg",
                                               ".srt", ".woff2"}
SKILL_FRONTMATTER_KEYS = frozenset({"name", "description", "read_for", "user-invocable", "disable-model-invocation"})
PACKAGE_CACHE_LIMIT = 64
_FOLDER_TIME_IS_LATE = platform.family() == "windows"

ID = {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,63}$"}
VERSION = {"type": "string", "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+$"}
_TEXT = {"type": "string"}


def _object(required, properties):
    return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}


_BASE = {"schema_version": {"const": 1}, "id": ID, "version": VERSION,
         "scope_kinds": {"type": "array", "items": {"enum": ["project", "ecosystem"]}, "uniqueItems": True,
                         "minItems": 1},
         "skills": {"type": "array", "items": _object(["id", "path"], {"id": ID, "path": _TEXT}), "maxItems": 32}}
ROLE_SCHEMA = _object([*_BASE, "brief", "scope_brief", "default_tool_policy"], {
    **_BASE, "brief": _TEXT, "scope_brief": {"const": "ecosystem-agent"},
    "external_connections": {"type": "array", "items": ID, "uniqueItems": True, "maxItems": 4},
    "default_tool_policy": {"type": "object", "additionalProperties": {"enum": ["allow", "signoff", "deny"]}}})
PLUGIN_SCHEMA = _object([*_BASE, "description", "config_schema", "tools", "rules"], {
    **_BASE, "description": {"type": "string", "minLength": 1, "maxLength": 600},
    "config_schema": _TEXT, "tools": _TEXT, "rules": _TEXT})


def _error(message):
    raise DomainError("invalid_artifact", message)


def skill_metadata_problem(metadata, name, path, *, also=()) -> str | None:
    """``name`` is the name the front matter must have; ``also`` accepts older names."""
    if not isinstance(metadata, dict) or set(metadata) - SKILL_FRONTMATTER_KEYS:
        return f"Procedure-only skill has unsupported frontmatter: {path}"
    description = metadata.get("description")
    if metadata.get("name") not in (name, *also) or not isinstance(description, str) or not 1 <= len(description) <= 600:
        return f"Skill metadata must name {name} and contain a bounded description"
    if "read_for" in metadata:
        read_for = metadata["read_for"]
        if not isinstance(read_for, str) or "\n" in read_for.strip() or not 1 <= len(read_for.strip()) <= 160:
            return "Skill read_for must be one line of 1 to 160 characters"
    for option in ("user-invocable", "disable-model-invocation"):
        if option in metadata and not isinstance(metadata[option], bool):
            return f"Skill option {option} must be boolean"
    return None


def skill_file_problem(path, data, *, in_skill=None) -> str | None:
    """``in_skill`` is the path below the skill's folder; only examples/ may hold source files."""
    parts = PurePosixPath(path if in_skill is None else in_skill).parts
    suffixes = EXAMPLE_FILE_SUFFIXES if len(parts) > 1 and parts[0] == "examples" else SKILL_FILE_SUFFIXES
    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in suffixes:
        return f"Executable or unsupported skill file: {path}"
    if suffix in (".md", ".txt") and b"!`" in data:
        return f"Executable skill substitutions are not supported: {path}"
    return None


def _frontmatter(text):
    return re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)


def _skill_problem(metadata, name, path, files):
    return skill_metadata_problem(metadata, name, path) or next(
        filter(None, (skill_file_problem(file, data) for file, data in sorted(files.items()))), None)


def extension_skill(entry, files) -> tuple[str, dict | None, str | None]:
    """(name, front matter, problem) of an extension's skill; ``files`` are keyed by path below its folder."""
    name = "qorqut-plugin-" + entry["entry_id"]
    try:
        match = _frontmatter(files.get("SKILL.md", b"").decode("utf-8"))
        frontmatter = parse_yaml(match[1]) if match else None
    except UnicodeDecodeError:
        return name, None, f"Skill text is not UTF-8: {entry['path']}"
    except DomainError as exc:
        return name, None, f"{exc.message}: {entry['path']}"
    return name, frontmatter, _skill_problem(frontmatter, name, entry["path"], files)


def native_skill_frontmatter(kind, name, files) -> dict:
    try:
        match = _frontmatter(files["SKILL.md"].decode("utf-8"))
        frontmatter = parse_yaml(match[1]) if match else {}
    except (UnicodeDecodeError, DomainError) as exc:
        raise DomainError("invalid_agentic_skill", "Managed native skill has invalid frontmatter") from exc
    if kind == "plugin" and (problem := _skill_problem(frontmatter, name, "SKILL.md", files)):
        raise DomainError("invalid_agentic_skill", problem)
    if (not isinstance(frontmatter, dict) or frontmatter.get("name") != name
            or not isinstance(frontmatter.get("description"), str)):
        raise DomainError("invalid_agentic_skill",
                          "Managed native skill must retain its registered name and description")
    return frontmatter


def content_hash(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def files_digest(files: Mapping[str, bytes]) -> str:
    index = {name: content_hash(data) for name, data in files.items()}
    return content_hash(json.dumps(index, sort_keys=True, separators=(",", ":")).encode())


def relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        _error("Artifact paths must be nonempty relative POSIX paths")
    path = PurePosixPath(value)
    if path.is_absolute() or {"", ".", ".."} & set(value.split("/")):
        _error(f"Unsafe artifact path: {value}")
    return str(path)


def validate_schema(value: Any, schema: dict, label: str) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda err: str(err.path))
    if errors:
        _error(f"{label}: {errors[0].message}")


@dataclass(frozen=True)
class ArtifactPackage:
    kind: str
    manifest: Mapping[str, Any]
    manifest_path: str
    files: Mapping[str, bytes]
    digest: str
    skills: tuple[Mapping[str, Any], ...]

    @property
    def id(self):
        return self.manifest["id"]

    @property
    def version(self):
        return self.manifest["version"]

    @property
    def ref(self):
        return {"id": self.id, "version": self.version, "digest": self.digest}


def validate_policy(policy: Mapping[str, str], registry: Any) -> None:
    for name, mode in policy.items():
        if mode not in {"allow", "signoff", "deny"}:
            _error(f"Invalid policy mode for {name}: {mode}")
        if name in retired_operations.REMOVED:
            continue  # published roles may still list removed tools
        try:
            descriptor = registry.metadata(name)
        except (KeyError, DomainError):
            descriptor = None
        if descriptor is None or descriptor.name != name:
            if mode == "deny":  # e.g. a tool of an extension that is not installed
                continue
            _error(f"Unknown canonical operation: {name}")
        if mode == "signoff" and not descriptor.supports_signoff:
            _error(f"Operation {name} does not support deterministic signoff")


def artifact_file(root: Path, name: str) -> bytes:
    """``root`` must already be resolved."""
    path = root / name
    if any(part.is_symlink() for part in [path, *path.parents] if part != root.parent):
        _error(f"Symlinks are not publishable: {name}")
    if not path.is_file() or not path.resolve().is_relative_to(root):
        _error(f"Missing artifact file: {name}")
    data = path.read_bytes()
    if len(data) > 1_000_000:
        _error(f"Artifact file exceeds size limit: {name}")
    return data


def load_package(source: Path, manifest_path: str, kind: str, registry: Any) -> ArtifactPackage:
    if kind not in {"role", "plugin"}:
        _error("Artifact kind must be role or plugin")
    try:
        root = Path(source).resolve(strict=True)
    except OSError as exc:
        raise DomainError("missing_artifact", "Registered artifact source is missing") from exc
    files: dict[str, bytes] = {}

    def read(name):
        name = relative_path(name)
        files[name] = artifact_file(root, name)
        return files[name]

    def decoded(name):
        try:
            return read(name).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DomainError("invalid_artifact", f"Expected UTF-8 text: {name}") from exc

    manifest_path = relative_path(manifest_path)
    manifest = parse_yaml(decoded(manifest_path))
    validate_schema(manifest, ROLE_SCHEMA if kind == "role" else PLUGIN_SCHEMA, manifest_path)
    if kind == "role":
        brief = decoded(manifest["brief"]).strip()
        if not brief or len(brief) > 10000:
            _error("Mandatory role brief must contain 1 to 10000 characters")
        if manifest["scope_kinds"] != ["ecosystem"]:
            _error("A role's scope_kinds must be [ecosystem]")
        validate_policy(manifest["default_tool_policy"], registry)
    else:
        schema = parse_yaml(decoded(manifest["config_schema"]))
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as exc:
            raise DomainError("invalid_artifact", f"Invalid plugin config schema: {exc}") from exc
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            _error("Plugin config schema must reject unknown fields")
        tools = parse_yaml(decoded(manifest["tools"]))
        rules = parse_yaml(decoded(manifest["rules"]))
        if not isinstance(tools, dict) or not isinstance(tools.get("tools"), dict) or not isinstance(rules, dict):
            _error("Plugin tools and rules must be structured mappings")
        for alias, definition in tools["tools"].items():
            if (not isinstance(definition, dict) or not isinstance(definition.get("tool"), str)
                    or not isinstance(definition.get("hidden", False), bool)):
                _error(f"Invalid plugin tool definition: {alias}")

    skills = {}
    for entry in manifest["skills"]:
        identity = entry["id"]
        if identity in skills:
            _error(f"Duplicate skill ID: {identity}")
        path = relative_path(entry["path"])
        if PurePosixPath(path).name != "SKILL.md":
            _error(f"Skill path must name SKILL.md: {path}")
        match = _frontmatter(decoded(path))
        if not match:
            _error(f"Skill requires YAML frontmatter: {path}")
        metadata = parse_yaml(match[1])
        name = f"qorqut-{kind}-{identity}"
        # Published artifacts are immutable, so the host's older name stays accepted.
        if problem := skill_metadata_problem(metadata, name, path, also=(f"bazarlyk-{kind}-{identity}",)):
            _error(problem)
        folder = str(PurePosixPath(path).parent)
        for child in sorted((root / folder).rglob("*")):
            if child.is_symlink():
                _error(f"Skill contains a symlink: {child.relative_to(root)}")
            if not child.is_file():
                continue
            in_skill = child.relative_to(root / folder).as_posix()
            file = child.relative_to(root).as_posix()
            if skill_file_problem(file, b"", in_skill=in_skill) or private_files.mode_of(child.stat(), mask=0o111):
                _error(f"Executable or unsupported skill file: {child.relative_to(root)}")
            if problem := skill_file_problem(file, read(file), in_skill=in_skill):
                _error(problem)
        skills[identity] = {
            "id": identity, "name": name, "description": metadata["description"], "source_path": path,
            "subtree": folder, "materialization_hash": files_digest(
                {file: data for file, data in files.items() if file.startswith(folder + "/")})}
    if len(files) > 200 or sum(map(len, files.values())) > 5_000_000:
        _error("Artifact exceeds the bounded file count or total size")
    if kind == "role":
        # Bytes and digest stay as published; only the policy drops removed tools.
        manifest = {**manifest, "default_tool_policy": retired_operations.without_removed(
            manifest["default_tool_policy"], registry)}
    return ArtifactPackage(kind, freeze(manifest), manifest_path, MappingProxyType(files), files_digest(files),
                           tuple(freeze(skill) for skill in skills.values()))


class Catalog:
    """Registered published artifacts; a validated package is reused while its store's inventory is unchanged."""

    def __init__(self, database: Any, runtime_root: Path, registry: Any):
        self.database = database
        self.root = Path(runtime_root).resolve()
        self.registry = registry
        self._packages: OrderedDict[tuple, tuple[ArtifactPackage, tuple]] = OrderedDict()
        self._packages_lock = Lock()

    def artifact_path(self, package: ArtifactPackage) -> Path:
        return (self.root / "artifacts" / (package.kind + "s") / package.id / package.version
                / package.digest.removeprefix("sha256:"))

    def get(self, kind: str, ref: Mapping[str, str], *, connection=None) -> ArtifactPackage:
        if connection is None:
            with self.database.read() as uow:
                return self.get(kind, ref, connection=uow.connection)
        row = connection.execute(
            "SELECT * FROM artifacts WHERE kind=? AND artifact_id=? AND version=? AND digest=?",
            (kind, ref["id"], ref["version"], ref["digest"]),
        ).fetchone()
        if row is None:
            raise DomainError("missing_artifact", f"Unpublished {kind} {ref['id']}@{ref['version']}")
        root = Path(row["stored_path"])
        if not root.resolve().is_relative_to(self.root / "artifacts"):
            _error("Published artifact is outside its registered store")
        manifest_path = json.loads(row["metadata_json"])["manifest_path"]
        key = (kind, ref["id"], ref["version"], ref["digest"], str(root), manifest_path)
        with self._packages_lock:
            cached = self._packages.get(key)
        if cached is not None:
            package, signature = cached
            memo = unit_memo()  # one unit of work takes the store's inventory once
            if memo is not None and memo.get((self, "package", key)) is package:
                return package
            current = self._signature(root)
            if current is not None and (current == signature or self._unchanged(root, package)):
                self._remember(key, package, current)
                if memo is not None:
                    memo[(self, "package", key)] = package
                return package
        package = load_package(root, manifest_path, kind, self.registry)
        if package.digest != ref["digest"]:
            raise DomainError("artifact_conflict", f"Published bytes changed: {kind} {ref['id']}@{ref['version']}")
        if {item.relative_to(root).as_posix() for item in root.rglob("*")
                if item.is_file() or item.is_symlink()} != set(package.files):
            raise DomainError("artifact_conflict", f"Published file set changed: {kind} {ref['id']}")
        self._remember(key, package, self._signature(root))
        return package

    def _remember(self, key, package, signature):
        if signature is None:
            return
        with self._packages_lock:
            self._packages[key] = (package, signature)
            self._packages.move_to_end(key)
            while len(self._packages) > PACKAGE_CACHE_LIMIT:
                self._packages.popitem(last=False)

    @staticmethod
    def _signature(root: Path):
        """Stat inventory of everything below ``root``, or None when unreadable."""
        entries = []
        try:
            pending = [(os.path.realpath(root, strict=True), "")]
            while pending:
                directory, prefix = pending.pop()
                with os.scandir(directory) as found:
                    for entry in found:
                        info = entry.stat(follow_symlinks=False)
                        is_folder = stat.S_ISDIR(info.st_mode)
                        if is_folder and _FOLDER_TIME_IS_LATE:  # a Windows scan can report older folder times
                            info = os.lstat(entry.path)
                        name = prefix + entry.name
                        # A Windows scan reports file number 0.
                        entries.append((name, stat.S_ISLNK(info.st_mode), info.st_size, info.st_mtime_ns,
                                        info.st_ino or entry.inode(), info.st_mode))
                        if is_folder:
                            pending.append((entry.path, name + "/"))
        except OSError:
            return None
        return tuple(sorted(entries))

    @staticmethod
    def _unchanged(root: Path, package: ArtifactPackage) -> bool:
        try:
            root = root.resolve(strict=True)
            items = list(root.rglob("*"))
            if any(item.is_symlink() for item in items) or set(package.files) != {
                    item.relative_to(root).as_posix() for item in items if item.is_file()}:
                return False
            files = {name: (root / name).read_bytes() for name in package.files}
        except OSError:
            return False
        return all(len(data) <= 1_000_000 for data in files.values()) and files_digest(files) == package.digest


_DECLARED_TOOLS: dict[str, tuple[frozenset[str], frozenset[str]]] = {}


def _plugin_tools(package):
    known = _DECLARED_TOOLS.get(package.digest)
    if known is None:
        definitions = parse_yaml(package.files[package.manifest["tools"]].decode())["tools"].values()
        known = (frozenset(value["tool"] for value in definitions),
                 frozenset(value["tool"] for value in definitions if not value.get("hidden")))
        if len(_DECLARED_TOOLS) >= PACKAGE_CACHE_LIMIT:
            _DECLARED_TOOLS.clear()
        _DECLARED_TOOLS[package.digest] = known
    return known


def declared_plugin_tools(package):
    return _plugin_tools(package)[0]


def visible_plugin_tools(package):
    """Without the hidden aliases, which stay callable."""
    return _plugin_tools(package)[1]
