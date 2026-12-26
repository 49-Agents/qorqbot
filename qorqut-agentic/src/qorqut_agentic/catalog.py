from __future__ import annotations

import os
import posixpath
import threading
from collections import Counter, OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

from .errors import UnavailableError, UnsafePathError
from .files import FileEntry, split_path
from .layout import AREAS, package_of, place
from .schemas import (ACQUISITION_MODES, DEFAULT_TOOL_LIMITS, MANIFEST_SCHEMA, TEXT_REF_KINDS, TOOL_DEFINITION_SCHEMA,
                      WORKFLOW_SCHEMA, check_embedded_schema, schema_issues, validate_instance)
from .steps import TOOL, ancestors, postorder, step_issues, workflow_ref_uses
from .util import ensure, is_id, load_cache_enabled, load_yaml, remember, sha256_hex, split_frontmatter

MANIFEST_NAME = "agentic.yaml"


class Source(Protocol):
    prefix: str | None
    files: dict[str, FileEntry]
    special: dict[str, str]

    def read(self, rel: str) -> bytes: ...


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    severity: str = "error"
    package_id: str | None = None
    entry_ref: str | None = None
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "severity": self.severity, **vars(self)}

    def key(self) -> tuple[str, str, str | None, str | None, str | None]:
        return self.severity, self.code, self.package_id, self.entry_ref, self.message


# ``path`` is relative to the package and ``root_path`` to the authoring root, here and in Entry.
@dataclass(frozen=True)
class ResourceInfo:
    path: str
    root_path: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return dict(vars(self))


@dataclass
class Package:
    id: str
    name: str
    description: str
    dir: str
    manifest_path: str
    manifest_sha256: str
    source: dict[str, Any] | None
    native: dict[str, Any] | None
    entry_ids: list[str] = field(default_factory=list)


@dataclass
class Entry:
    ref: str
    package_id: str
    entry_id: str
    kind: str
    description: str
    when_to_use: str
    path: str
    root_path: str
    declared_requires: tuple[str, ...]
    requires: tuple[str, ...]  # also what a workflow's definition names
    work_types: tuple[str, ...]
    project_ids: tuple[str, ...]
    native: dict[str, Any] | None
    revision: str
    bundle_revision: str
    resources: tuple[ResourceInfo, ...]
    definition: dict[str, Any] | None = None
    code_revision: str | None = None

    @property
    def scope(self) -> str:
        return "scoped" if self.work_types or self.project_ids else "global"

    @property
    def file_paths(self) -> set[str]:
        return {self.root_path, *(item.root_path for item in self.resources)}


@dataclass(frozen=True)
class Selection:
    """What a caller may see; ``None`` restricts nothing."""

    package_ids: frozenset[str] | None = None
    project_id: str | None = None
    work_type: str | None = None

    @classmethod
    def from_value(cls, value: "Selection | dict[str, Any] | None") -> "Selection":
        if isinstance(value, Selection):
            return value
        value = {} if value is None else value
        ensure(isinstance(value, dict), "selection must be an object")
        unknown = set(value) - {"package_ids", "project_id", "work_type"}
        ensure(not unknown, f"unknown selection field(s): {sorted(unknown)}")
        chosen = dict(value)
        ids = chosen.get("package_ids")
        if ids is not None:
            ensure(isinstance(ids, (list, tuple, set, frozenset)) and all(isinstance(item, str) for item in ids),
                   "selection.package_ids must be a list of strings")
            chosen["package_ids"] = frozenset(ids)
        for key in ("project_id", "work_type"):
            ensure(isinstance(chosen.get(key), str | None), f"selection.{key} must be a string")
        return cls(**chosen)

    def to_dict(self) -> dict[str, Any]:
        return {**vars(self), "package_ids": None if self.package_ids is None else sorted(self.package_ids)}

    def enables(self, package_id: str) -> bool:
        return self.package_ids is None or package_id in self.package_ids


def bundle_digest(parts: Iterable[tuple[str, str]]) -> str:
    return sha256_hex("".join(f"{path}\0{sha}\n" for path, sha in sorted(set(parts))).encode("utf-8"))


def source_revision(source: Source) -> str:
    return bundle_digest((rel, entry.sha256) for rel, entry in source.files.items() if rel.split("/", 1)[0] in AREAS)


class Catalog:
    def __init__(self, source: Source) -> None:
        self.source = source
        self.packages: dict[str, Package] = {}
        self.entries: dict[str, Entry] = {}
        self.issues: list[Issue] = []
        self.revision = source_revision(source)

    def get(self, ref: str) -> Entry | None:
        return self.entries.get(ref)

    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    def issues_of(self, ref: str) -> list[dict[str, Any]]:
        return [issue.to_dict() for issue in self.issues if issue.entry_ref == ref][:20]

    def read_text(self, rel: str) -> str:
        return self.source.read(rel).decode("utf-8")

    def dependency_closure(self, ref: str) -> list[str]:
        return postorder(lambda name: self.entries[name].requires if name in self.entries else (), [ref])[:-1]

    def availability(self, entry: Entry, selection: Selection) -> tuple[bool, list[str]]:
        if not selection.enables(entry.package_id):
            return False, [f"package {entry.package_id!r} is not enabled for this selection"]
        problems = []
        for ref in self.dependency_closure(entry.ref):
            target = self.entries.get(ref)
            if target is None:
                problems.append(f"dependency {ref} is not available")
            elif not selection.enables(target.package_id):
                problems.append(f"dependency {ref} is unavailable: package {target.package_id!r} is not enabled")
        return not problems, problems

    def require_available(self, entry: Entry, selection: Selection, label: str = "") -> Entry:
        available, problems = self.availability(entry, selection)
        ensure(available, f"{label}{entry.ref} is unavailable: {'; '.join(problems)}", UnavailableError, ref=entry.ref,
               diagnostics=problems)
        return entry

    @staticmethod
    def applicability(entry: Entry, selection: Selection) -> tuple[bool, list[str]]:
        reasons = [f"applies to {what} {list(allowed)}, not {chosen!r}" for what, allowed, chosen in (
            ("work types", entry.work_types, selection.work_type), ("projects", entry.project_ids, selection.project_id))
            if chosen is not None and allowed and chosen not in allowed]
        return not reasons, reasons

    def describe(self, entry: Entry, selection: Selection) -> dict[str, Any]:
        available, unavailable = self.availability(entry, selection)
        applicable, inapplicable = self.applicability(entry, selection)
        package = self.packages[entry.package_id]

        def fields(*names):
            return {name: getattr(entry, name) for name in names}

        return {**fields("ref", "package_id", "entry_id", "kind", "description", "when_to_use", "path", "root_path"),
                **place(package.dir), "scope": entry.scope,
                "applicability": {"work_types": list(entry.work_types), "project_ids": list(entry.project_ids)},
                "requires": list(entry.requires), "source": deepcopy(package.source),
                **fields("revision", "bundle_revision", "code_revision"), "available": available,
                "applicable": applicable, "diagnostics": unavailable + inapplicable}

    def search(self, selection: Selection, *, query: str | None = None, kinds: Iterable[str] | None = None,
               package_ids: Iterable[str] | None = None, include_unavailable: bool = False,
               include_inapplicable: bool = False) -> list[dict[str, Any]]:
        kinds, package_ids = set(kinds or ()), set(package_ids or ())
        words = (query or "").lower().split()
        results = []
        for ref, entry in sorted(self.entries.items()):
            if kinds and entry.kind not in kinds or package_ids and entry.package_id not in package_ids:
                continue
            package = self.packages[entry.package_id]
            text = " ".join([ref, entry.kind, entry.description, entry.when_to_use, package.name, package.description,
                             *entry.work_types, *entry.project_ids]).lower()
            if all(word in text for word in words):
                found = self.describe(entry, selection)
                if (found["available"] or include_unavailable) and (found["applicable"] or include_inapplicable):
                    results.append(found)
        return results


CATALOG_CACHE_LIMIT = 8
# The parsed state of trees by their exact content, never by times; hits and misses copy it, so nobody shares it.
_CATALOGS: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_CATALOGS_LOCK = threading.Lock()
_CATALOGS_PID = os.getpid()


def _content_key(source: Source) -> tuple:
    return (frozenset(source.files.items()), frozenset(source.special.items()),
            bool(getattr(source, "legacy_nonempty", False)))


def load_catalog(source: Source) -> Catalog:
    cache = (globals(), "_CATALOGS", CATALOG_CACHE_LIMIT, _content_key(source)) if load_cache_enabled() else None
    parsed = remember(*cache) if cache else None
    if parsed is None:
        catalog = _parse_catalog(source)
        if cache:
            remember(*cache, deepcopy({name: value for name, value in vars(catalog).items() if name != "source"}))
        return catalog
    catalog = Catalog.__new__(Catalog)
    vars(catalog).update(deepcopy(parsed), source=source)
    return catalog


class _Invalid(Exception):
    def __init__(self, code: str, messages: str | list[str], path: str | None = None):
        self.code, self.path = code, path
        self.messages = [messages] if isinstance(messages, str) else messages


def _parse_file(data, schema, code, path):
    try:
        value = load_yaml(data if isinstance(data, str) else data.decode("utf-8"))
    except UnicodeDecodeError:
        raise _Invalid(code, f"{MANIFEST_NAME} is not UTF-8", path) from None
    except ValueError as exc:
        raise _Invalid(code, str(exc), path) from exc
    if problems := schema_issues(value, schema):
        raise _Invalid(code, problems, path)
    return value


def _parse_catalog(source: Source) -> Catalog:
    catalog = Catalog(source)
    issues = catalog.issues
    if getattr(source, "legacy_nonempty", False):
        issues.append(Issue("layout_migration_required", "legacy packages/ requires layout migration", path="packages"))
    folders = set()
    for rel in sorted({*source.files, *source.special}):
        area, *rest = rel.split("/")
        if area == "user-preferences":
            folders.add(area)
        elif area in AREAS and len(rest) > 1:
            folders.add(f"{area}/{rest[0]}")
        elif area in AREAS and rest:
            issues.append(Issue("stray_file", f"file directly under {area}/ is ignored: {rel}", "warning", path=rel))
    for rel, kind in sorted(source.special.items()):
        issues.append(Issue("symlink_not_allowed" if kind == "symlink" else "special_file_not_allowed",
                            f"{kind} in the catalog tree is not allowed: {rel}", package_id=package_of(rel), path=rel))
    names = Counter(posixpath.basename(folder) for folder in folders)
    valid: dict[str, Entry] = {}
    declared: set[str] = set()
    for folder in sorted(folders):
        name = posixpath.basename(folder)
        if names[name] > 1:
            issues.append(Issue("duplicate_package_id", f"package id {name!r} occurs in multiple areas", package_id=name,
                                path=folder))
            continue
        try:
            _load_package(catalog, folder, name, valid, declared)
        except _Invalid as bad:
            issues += [Issue(bad.code, message, package_id=name if is_id(name) else None, path=bad.path or folder)
                       for message in bad.messages]
    _prune_unresolvable(catalog, valid, declared)
    _prune_cycles(catalog, valid)
    _prune_unresolvable(catalog, valid, declared)
    catalog.entries = valid
    for package in catalog.packages.values():
        package.entry_ids = sorted(entry.entry_id for entry in valid.values() if entry.package_id == package.id)
    return catalog


def _load_package(catalog, folder, name, built, declared):
    if name == "user-preferences" != folder:
        raise _Invalid("invalid_package_dir", "user-preferences is reserved for the singleton area")
    if not is_id(name):
        raise _Invalid("invalid_package_dir", f"package directory name is not a valid ID: {name!r}")
    path = f"{folder}/{MANIFEST_NAME}"
    if path not in catalog.source.files:
        raise _Invalid("missing_manifest", f"package {name!r} has no {MANIFEST_NAME}", path)
    data = catalog.source.read(path)
    manifest = _parse_file(data, MANIFEST_SCHEMA, "invalid_manifest", path)
    if manifest["id"] != name:
        raise _Invalid("package_id_mismatch",
                       f"manifest id {manifest['id']!r} must equal its directory name {name!r}", path)
    package = catalog.packages[name] = Package(
        name, manifest["name"], manifest["description"], folder, path, sha256_hex(data), manifest.get("source"),
        manifest.get("native"))
    for raw in manifest["entries"]:
        ref = f"{name}/{raw['id']}"
        try:
            if ref in declared:
                built.pop(ref, None)
                raise _Invalid("duplicate_entry_id", f"duplicate entry id {raw['id']!r}")
            declared.add(ref)
            built[ref] = _build_entry(catalog, package, ref, raw)
        except _Invalid as bad:
            catalog.issues += [Issue(bad.code, message, package_id=name, entry_ref=ref, path=bad.path or path)
                               for message in bad.messages]


def _resources(source, package, paths):
    return [ResourceInfo(rel[len(package.dir) + 1:], rel, source.files[rel].sha256, source.files[rel].size)
            for rel in paths]


def _files_under(source, folder):
    return sorted(rel for rel in source.files if rel.startswith(folder + "/"))


def _build_entry(catalog, package, ref, raw):
    source, kind = catalog.source, raw["kind"]
    try:
        split_path(raw["path"], field="entry path")
    except UnsafePathError as exc:
        raise _Invalid("unsafe_entry_path", exc.message) from exc
    path = f"{package.dir}/{raw['path']}"
    if path in source.special:
        raise _Invalid("symlink_not_allowed", f"entry file is a {source.special[path]}: {path}", path)
    if path not in source.files:
        raise _Invalid("missing_entry_file", f"entry file does not exist: {path}", path)
    data = source.read(path)
    text = ""
    if kind != "template":
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise _Invalid("invalid_encoding", f"{kind} file is not UTF-8: {path}", path) from None
    resources: list[ResourceInfo] = []
    definition = code_revision = None
    named: list[str] = []
    if kind == "skill":
        if posixpath.basename(path) != "SKILL.md":
            raise _Invalid("invalid_skill_path", f"skill entry path must end in SKILL.md: {raw['path']}", path)
        problem = split_frontmatter(text)[1]
        if problem:
            raise _Invalid("invalid_frontmatter", f"SKILL.md frontmatter: {problem}", path)
        resources = _resources(source, package, (rel for rel in _files_under(source, posixpath.dirname(path))
                                                 if rel not in (path, package.manifest_path)))
    elif kind == "tool":
        definition = _parse_file(text, TOOL_DEFINITION_SCHEMA, "invalid_tool_definition", path)
        for key in ("input_schema", "output_schema"):
            if bad := check_embedded_schema(definition[key]):
                raise _Invalid("invalid_tool_definition", f"{key} is not a usable JSON Schema: {bad}", path)
        resources = _resources(source, package, _tool_files(source, package, definition, path))
        code_revision = bundle_digest((item.root_path, item.sha256) for item in resources)
        definition["limits"] = {**DEFAULT_TOOL_LIMITS, **definition.get("limits", {})}
    elif kind == "workflow":
        definition = _parse_file(text, WORKFLOW_SCHEMA, "invalid_workflow", path)
        messages = workflow_semantic_issues(definition)
        if definition["id"] != raw["id"]:
            messages.append(f"workflow id {definition['id']!r} must equal its entry id {raw['id']!r}")
        if messages:
            raise _Invalid("invalid_workflow", messages, path)
        definition.setdefault("arguments", [])
        for step in definition["steps"]:
            step.setdefault("depends_on", [])
        named = [use[0] for use in workflow_ref_uses(definition)]
    requires = tuple(raw.get("requires", ()))
    if ref in requires:
        raise _Invalid("dependency_cycle", f"{ref} requires itself", path)
    revision = sha256_hex(data)
    scope = raw.get("applicability", {})
    return Entry(
        ref, package.id, raw["id"], kind, raw["description"], raw["when_to_use"], raw["path"], path, requires,
        tuple(dict.fromkeys([*requires, *named])), tuple(scope.get("work_types", ())), tuple(scope.get("project_ids", ())),
        raw.get("native"), revision, bundle_digest([(path, revision), *((r.root_path, r.sha256) for r in resources)]),
        tuple(resources), definition, code_revision)


def _tool_files(source, package, definition, path):
    """The files a tool is staged with, its code first."""
    code = f"{package.dir}/{definition['code']}"
    found: set[str] = set()
    for what, declared in [("tool code", definition["code"]),
                           *(("tool resource", item) for item in definition.get("resources", ()))]:
        try:
            split_path(declared, field=what)
        except UnsafePathError as exc:
            raise _Invalid("unsafe_tool_path", exc.message, path) from exc
        full = f"{package.dir}/{declared}"
        if full in source.special:
            raise _Invalid("symlink_not_allowed", f"{what} is a {source.special[full]}: {full}", full)
        files = [full] if full in source.files else _files_under(source, full) if what == "tool resource" else []
        if not files:
            raise _Invalid("missing_tool_resource", f"{what} does not exist: {full}", full)
        found.update(files)
    return [code, *sorted(found - {code})]


def workflow_semantic_issues(definition: dict[str, Any]) -> list[str]:
    steps = definition["steps"]
    messages = [f"duplicate step id {name!r}" for name, count in sorted(Counter(step["id"] for step in steps).items())
                if count > 1]
    graph = {step["id"]: list(step.get("depends_on", [])) for step in steps}
    for step in steps:
        for dep in step.get("depends_on", []):
            if dep == step["id"]:
                messages.append(f"step {dep!r} depends on itself")
            elif dep not in graph:
                messages.append(f"step {step['id']!r} depends on unknown step {dep!r}")
    if cycle := _find_cycle(graph):
        messages.append("step dependency cycle: " + " -> ".join(cycle))
    for step in steps:
        messages += step_issues(step["id"], step, ancestors(graph, step["id"]))
    if "output" in definition and (bad := check_embedded_schema(definition["output"]["schema"])):
        messages.append(f"output schema is not a usable JSON Schema: {bad}")
    seen = set()
    for argument in definition.get("arguments", []):
        what, mode, has_default = f"argument {argument['name']!r}", argument["acquisition"], "default" in argument
        if what in seen:
            messages.append(f"duplicate {what}")
        seen.add(what)
        if bad := check_embedded_schema(argument["schema"]):
            messages.append(f"{what} schema is not a usable JSON Schema: {bad}")
            continue
        if mode not in ACQUISITION_MODES:
            messages.append(f"{what} has unknown acquisition mode {mode!r}")
        if "step" not in argument:
            if mode == "ask_at_step":
                messages.append(f"{what} uses ask_at_step and must name its step")
        elif argument["step"] not in graph:
            messages.append(f"{what} names unknown step {argument['step']!r}")
        if mode in ("default", "confirm_default") and not has_default:
            messages.append(f"{what} uses {mode} and must define a default")
        if has_default and (problems := validate_instance(argument["default"], argument["schema"], limit=3)):
            messages.append(f"{what} default violates its schema: {problems[0]}")
    return messages


def _find_cycle(graph):
    done: set[str] = set()
    path: list[str] = []
    pending = [iter(sorted(graph))]
    while pending:
        node = next(pending[-1], None)
        if node is None:
            pending.pop()
            if path:
                done.add(path.pop())
        elif node in path:
            return [*path[path.index(node):], node]
        elif node in graph and node not in done:
            path.append(node)
            pending.append(iter(sorted(graph[node])))
    return None


def _prune_unresolvable(catalog, valid, declared):
    def problem(entry: Entry, target: str) -> str | None:
        if target in valid:
            return _kind_problem(entry, valid[target])
        package_id = target.split("/", 1)[0]
        if package_id not in catalog.packages:
            return f"package {package_id!r} is not in the catalog"
        return "that entry is invalid" if target in declared else "no such entry"

    before = None
    while before != len(valid):
        before = len(valid)
        for ref, entry in sorted(valid.items()):
            found = next(((target, bad) for target in entry.requires if (bad := problem(entry, target))), None)
            if found:
                catalog.issues.append(Issue("broken_reference", f"{ref} requires {found[0]}: {found[1]}",
                                            package_id=entry.package_id, entry_ref=ref, path=entry.root_path))
                del valid[ref]


def _kind_problem(entry, target):
    for ref, expected, what in workflow_ref_uses(entry.definition) if entry.kind == "workflow" else ():
        if ref == target.ref:
            if expected == TOOL and target.kind != "tool":
                return f"{what} must be a tool entry, found {target.kind}"
            if expected != TOOL and target.kind not in TEXT_REF_KINDS:
                return f"{what} must be one of {list(TEXT_REF_KINDS)}, found {target.kind}"
    return None


def _prune_cycles(catalog, valid):
    """Drop the strongly connected entries (Kosaraju), reporting a component after those it depends on."""
    graph = {ref: [target for target in valid[ref].requires if target in valid] for ref in sorted(valid)}
    dependents: dict[str, list[str]] = {ref: [] for ref in graph}
    for ref, targets in graph.items():
        for target in targets:
            dependents[target].append(ref)
    seen: set[str] = set()
    components = [sorted(postorder(dependents.__getitem__, [ref], seen))
                  for ref in reversed(postorder(graph.__getitem__, graph)) if ref not in seen]
    for members in reversed(components):
        first = members[0]
        if len(members) > 1 or first in graph[first]:
            entry = valid[first]
            catalog.issues.append(Issue("dependency_cycle", "dependency cycle among: " + ", ".join(members),
                                        package_id=entry.package_id, entry_ref=first, path=entry.root_path))
            for member in members:
                del valid[member]
