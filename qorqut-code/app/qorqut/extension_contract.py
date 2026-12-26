"""The extension checker (docs/EXTENSION-CONTRACT.md)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from functools import cache, wraps
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
from types import SimpleNamespace

from qorqut.catalog.packages import artifact_file, skill_file_problem, skill_metadata_problem
from qorqut.catalog.sources import load_sources
from qorqut.extensions import EXTENSION_ID, FACTORY
from qorqut_agentic.authoring import read_snapshot
from qorqut_agentic.behavior.instructions import skill_gate_covers, skill_gate_tools
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.files import OverlaySource
from qorqut_agentic.layout import import_dir
from qorqut_agentic.schemas import WORKFLOW_SCHEMA, schema_issues
from qorqut_agentic.steps import step_ref_uses
from qorqut_agentic.catalog import load_catalog, workflow_semantic_issues
from qorqut_agentic.util import load_yaml, split_frontmatter
from qorqut_operations.contracts import OPERATION_NAME
from qorqut_operations.errors import DomainError
from qorqut_operations.global_agents import SUPPORTED_GLOBAL_ROLES
from qorqut_operations.tasks.models import FIELD_TYPES, definition_problem, field_name_accepted
from qorqut_operations.tasks.record_types import TYPE_ID
from qorqut_operations.tasks.types import TYPES
from qorqut_system import private_files

MANIFEST = "extension.yaml"
VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
# Comma-joined comparisons; not a library's grammar, so every interpreter answers alike.
_COMPARISON = r"(?:>=|<=|==|!=|>|<)[0-9]+\.[0-9]+\.[0-9]+"
SPECIFIER = re.compile(rf"^{_COMPARISON}(?:,{_COMPARISON})*$")
EVERY = re.compile(r"^([0-9]+)([mhd])$")
UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400}
DELIVERIES = ("built-in", "downloadable")
PLATFORMS = ("linux", "mac", "windows")
SETUP_KINDS = ("none", "key", "sign-in", "pairing")
FIELDS_KINDS = ("key", "pairing")
HOOK_POINTS = ("start", "owner_message", "after_tool", "stop", "timed")
HOOK_KEYS = frozenset({"id", "at", "text", "tools", "every", "if_used", "unless_used"})
CONDITION_POINTS = ("after_tool", "stop")
RECORD_KEYS = frozenset({"id", "based_on", "label", "plural", "fields"})
RECORD_FIELD_KEYS = frozenset({"id", "label", "type", "values"})
RECORD_BASES = tuple(name for name in TYPES if name != "email")
WORKSPACE_KEYS = frozenset({"name", "lists"})
WORKSPACE_LIST_KEYS = frozenset({"id", "label", "icon", "record_types"})
WORKSPACE_ICONS = ("pencil", "newspaper", "list", "image", "video")
WORKSPACE_NAME_MAX = 40
WORKSPACE_LABEL_MAX = 40
WORKSPACE_LISTS_MAX = 4
WORKSPACE_RECORD_TYPES_MAX = 8
MANIFEST_KEYS = frozenset({"contract", "id", "name", "summary", "version", "delivery", "platforms", "requires", "code",
                           "setup", "agents", "runs", "workspace"})
RUNS_ALWAYS = "always"
# Keep in step with RETIRED_ROLE_IDS in tools/shipped_roles.py; installed manifests may still name them.
RETIRED_ROLE_IDS = frozenset({"global-worker"})
CHECKED = ("1, 2, 3, 4, 6, 7, 14, the README and plugin-part layout, the hook text files, the set-up guide, the workflow "
           "files, the skill files, symbolic links, skill names taken by packages that ship with Qorqbot and that the "
           "plugin part loads in the agentic layer, skill read_for tokens that cover Qorqbot's own tools")
NOT_CHECKED = "5, 8, 9, 10, 11, 12, 13"
LOADED = ("with --load also 5 (the tool names), 8 and 10, by loading the code part in a process of its own, and the "
          "release's rule (b) of the names and its id rule against the ids Qorqbot ships, where the checkout has them")
NOT_CHECKED_LOADED = "5 (that a skill's read_for covers each tool), 9, 11, 12, 13"
NAMES_NOT_CHECKED = ("The extension id was not checked against the names of Qorqbot's tables or the ids of the "
                     "extensions it ships: this Qorqbot is installed, without the release tools that know them.")
APP = Path(__file__).resolve().parents[1]


class ContractError(Exception):
    pass


@dataclass(frozen=True)
class SetupField:
    id: str
    label: str
    secret: bool = False


@dataclass(frozen=True)
class WorkspaceList:
    id: str
    label: str
    icon: str
    record_types: tuple[str, ...]


@dataclass(frozen=True)
class Workspace:
    name: str
    lists: tuple[WorkspaceList, ...]


@dataclass(frozen=True)
class Manifest:
    contract: int
    id: str
    name: str
    summary: str
    version: str
    delivery: str
    platforms: tuple[str, ...]
    requires_qorqbot: str
    requires_extensions: tuple[str, ...]
    factory: str | None
    setup_kind: str
    setup_fields: tuple[SetupField, ...]
    agents_allowed: tuple[str, ...]
    agents_on_after_setup: tuple[str, ...]
    setup_guide: str | None = None  # plugin-part path under instructions/
    setup_sign_in: bool = False
    setup_tools: tuple[str, ...] = ()  # the coordinator's whatever the status is
    runs: str | None = None  # RUNS_ALWAYS: services run while ready, with no agent
    workspace: Workspace | None = None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _matches(form, value):
    return form.fullmatch(value) if isinstance(value, str) else None


def _names(value, form=None, *, nonempty=True):
    return (isinstance(value, list) and (bool(value) or not nonempty)
            and all(isinstance(item, str) and (form is None or form.fullmatch(item)) for item in value))


def _repeated(values):
    return [value for value, count in Counter(values).items() if count > 1]


def _unknown(where, data, allowed):
    return [f"{where} has the unknown field {key!r}." for key in sorted(str(key) for key in set(data) - set(allowed))]


def _mappings(items, prefix, allowed, found):
    """(label, entry, unknown-field findings) of each mapping; others go to `found`."""
    for number, entry in enumerate(items, 1):
        where = f"{prefix} {number}"
        if isinstance(entry, dict):
            yield where, entry, _unknown(where, entry, allowed)
        else:
            found.append(f"{where} must be a mapping.")


def _section(parent, key, found, allowed=None, *, required=True):
    value = parent.get(key)
    if key not in parent:
        if required:
            found.append(f"`{key}` is missing.")
        return None
    if not isinstance(value, dict):
        found.append(f"`{key}` must be a mapping.")
        return None
    if allowed:
        found += _unknown(f"`{key}`", value, allowed)
    return value


def _setup_tools(value, kind, ext_id):
    if kind == "none":
        return ["`setup.tools` is allowed only when the setup kind is key, sign-in or pairing."]
    if not _names(value, OPERATION_NAME):
        return ["`setup.tools` must be a non-empty list of tool names."]
    if len(set(value)) != len(value):
        return ["`setup.tools` names a tool twice."]
    if isinstance(ext_id, str):
        for name in value:
            if not name.startswith(ext_id + "_"):
                return [f"`setup.tools` names {name!r}, which does not start with {ext_id + '_'!r}."]
    return []


def _role_findings(where, roles):
    known = ", ".join(sorted(SUPPORTED_GLOBAL_ROLES))
    return [f"{where} names {role!r}, which is not a role Qorqbot has ({known})." for role in roles
            if role not in SUPPORTED_GLOBAL_ROLES and role not in RETIRED_ROLE_IDS]


def _manifest_findings(data, folder):
    if not isinstance(data, dict):
        return [f"{MANIFEST} must be a mapping of fields."]
    found = _unknown(MANIFEST, data, MANIFEST_KEYS)
    say = found.append
    has_code = (folder / "code").is_dir()
    for key in ("contract", "id", "name", "summary", "version", "delivery", "platforms"):
        if key not in data:
            say(f"{MANIFEST} is missing the field {key!r}.")
    ext_id = data.get("id")
    if "id" in data:
        if not _matches(EXTENSION_ID, ext_id):
            say(f"The id {ext_id!r} is not lowercase letters, digits and underscores, starting with a letter, "
                "at most 32 characters.")
        if ext_id != folder.name:
            say(f"The folder name {folder.name!r} does not equal the id {ext_id!r}.")
    if "contract" in data and not (type(data["contract"]) is int and data["contract"] == 1):
        say("`contract` must be exactly 1.")
    for key in ("name", "summary"):
        if key in data and not _text(data[key]):
            say(f"`{key}` must be a non-empty string.")
    if "version" in data and not _matches(VERSION, data["version"]):
        say("`version` must be three numbers separated by dots, such as 1.0.0.")
    if "delivery" in data and data["delivery"] not in DELIVERIES:
        say("`delivery` must be 'built-in' or 'downloadable'.")
    platforms = data.get("platforms")
    if "platforms" in data and not (
            isinstance(platforms, list) and platforms and all(item in PLATFORMS for item in platforms)
            and len(set(platforms)) == len(platforms)):
        say("`platforms` must be a non-empty list of linux, mac and windows, each at most once.")

    requires = _section(data, "requires", found, ("qorqbot", "extensions"))
    if requires is not None:
        spec = requires.get("qorqbot")
        if "qorqbot" not in requires:
            say("`requires` is missing `qorqbot`.")
        elif not _text(spec):
            say("`requires.qorqbot` must be a non-empty string.")
        elif not SPECIFIER.fullmatch(spec.replace(" ", "")):
            say(f"`requires.qorqbot` {spec!r} must be comparisons against a version, such as '>=1.7.0' or "
                "'>=1.7.0,<2.0.0'.")
        if "extensions" in requires:
            needed = requires["extensions"]
            if not _names(needed, EXTENSION_ID, nonempty=False):
                say("`requires.extensions` must be a list of extension ids.")
            elif isinstance(ext_id, str) and ext_id in needed:
                say("`requires.extensions` names the extension itself.")

    code = _section(data, "code", found, required=False)
    if has_code and "code" not in data:
        say("The folder has a `code/` directory, so the manifest needs `code.factory`.")
    if not has_code and "code" in data:
        say("The manifest has `code` but the folder has no `code/` directory.")
    if code is not None:
        found += _unknown("`code`", code, ("factory",))
        factory = code.get("factory")
        match = _matches(FACTORY, factory)
        if "factory" not in code:
            say("`code` is missing `factory`.")
        elif not match:
            say(f"`code.factory` {factory!r} is not of the form module.path:function.")
        elif isinstance(ext_id, str):
            package = f"qorqut_{ext_id}"
            if match[1] != package and not match[1].startswith(package + "."):
                say(f"`code.factory` must be in the package {package!r}.")

    setup = _section(data, "setup", found, ("kind", "fields", "guide", "sign_in", "tools"))
    if setup is not None:
        kind = setup.get("kind")
        if "kind" not in setup:
            say("`setup` is missing `kind`.")
        elif kind not in SETUP_KINDS:
            say("`setup.kind` must be none, key, sign-in or pairing.")
        if kind == "key" and "fields" not in setup:
            say("`setup.fields` is required when the setup kind is key.")
        if kind not in FIELDS_KINDS and "fields" in setup:
            say("`setup.fields` is allowed only when the setup kind is key or pairing.")
        if "fields" in setup:
            found += _setup_fields(setup["fields"])
        if "guide" in setup:
            if kind == "none":
                say("`setup.guide` is allowed only when the setup kind is key, sign-in or pairing.")
            if not _text(setup["guide"]):
                say("`setup.guide` must be the path of a text file under instructions/.")
        if "sign_in" in setup:
            if type(setup["sign_in"]) is not bool:
                say("`setup.sign_in` must be true or false.")
            if kind != "key":
                say("`setup.sign_in` is allowed only when the setup kind is key.")
        if "tools" in setup:
            found += _setup_tools(setup["tools"], kind, ext_id)

    runs = data.get("runs")
    if "runs" in data:
        if not (isinstance(runs, str) and runs == RUNS_ALWAYS):
            say(f"`runs` must be '{RUNS_ALWAYS}'.")
        elif setup is not None and setup.get("kind") != "none":
            say("`runs` is allowed only when the setup kind is none.")

    agents = _section(data, "agents", found, ("allowed", "on_after_setup"))
    if agents is not None:
        allowed = agents.get("allowed")
        if "allowed" not in agents:
            say("`agents` is missing `allowed`.")
        elif not _names(allowed, nonempty=runs != RUNS_ALWAYS):
            say("`agents.allowed` must be a non-empty list of role names.")
        else:
            found += _role_findings("`agents.allowed`", allowed)
        if "on_after_setup" in agents:
            later = agents["on_after_setup"]
            if not _names(later, nonempty=False):
                say("`agents.on_after_setup` must be a list of role names.")
            else:
                found += _role_findings("`agents.on_after_setup`", later)
                for role in later:
                    if isinstance(allowed, list) and role in SUPPORTED_GLOBAL_ROLES and role not in allowed:
                        say(f"`agents.on_after_setup` names {role!r}, which is not in `agents.allowed`.")
    return found + _workspace_findings(data, folder)


def _setup_fields(fields):
    if not isinstance(fields, list) or not fields:
        return ["`setup.fields` must be a non-empty list."]
    found, seen = [], []
    for where, entry, unknown in _mappings(fields, "`setup.fields` entry", ("id", "label", "secret"), found):
        found += unknown
        found += [f"{where} needs a non-empty `{key}`." for key in ("id", "label") if not _text(entry.get(key))]
        if "secret" in entry and type(entry["secret"]) is not bool:
            found.append(f"{where} has a `secret` that is not true or false.")
        seen.append(entry.get("id"))
    return found + [f"`setup.fields` repeats the id {name!r}."
                    for name in _repeated(item for item in seen if isinstance(item, str))]


def _workspace_findings(data, folder):
    if "workspace" not in data:
        return []
    value = data["workspace"]
    if not isinstance(value, dict):
        return ["`workspace` must be a mapping with `name` and `lists`."]
    found = _unknown("`workspace`", value, WORKSPACE_KEYS)
    say = found.append
    name = value.get("name")
    if not _text(name) or len(name) > WORKSPACE_NAME_MAX:
        say(f"`workspace.name` must be 1 to {WORKSPACE_NAME_MAX} characters.")
    lists = value.get("lists")
    if not isinstance(lists, list) or not 1 <= len(lists) <= WORKSPACE_LISTS_MAX:
        say(f"`workspace.lists` must be a list of 1 to {WORKSPACE_LISTS_MAX} lists.")
        return found
    ext_id = data.get("id")
    declared = _record_ids(folder, ext_id if isinstance(ext_id, str) else folder.name)
    seen = []
    for where, entry, unknown in _mappings(lists, "`workspace.lists` entry", WORKSPACE_LIST_KEYS, found):
        found += unknown
        list_id = entry.get("id")
        if not _matches(TYPE_ID, list_id):
            say(f"{where} has an `id` that is not lowercase letters, digits and underscores.")
        else:
            seen.append(list_id)
            where = f"The list {list_id!r}"
        label = entry.get("label")
        if not _text(label) or len(label) > WORKSPACE_LABEL_MAX:
            say(f"{where} needs a `label` of 1 to {WORKSPACE_LABEL_MAX} characters.")
        if entry.get("icon") not in WORKSPACE_ICONS:
            say(f"{where} must have `icon` as one of {', '.join(WORKSPACE_ICONS)}.")
        record_types = entry.get("record_types")
        if not (_names(record_types, TYPE_ID) and len(record_types) <= WORKSPACE_RECORD_TYPES_MAX):
            say(f"{where} must have `record_types` as a list of 1 to {WORKSPACE_RECORD_TYPES_MAX} record type ids.")
            continue
        if len(set(record_types)) != len(record_types):
            say(f"{where} names a record type twice.")
        found += [f"{where} names the record type {item!r}, which its records.yaml does not declare."
                  for item in record_types if item not in declared]
    return found + [f"`workspace.lists` repeats the id {list_id!r}." for list_id in _repeated(seen)]


def _read(path):
    try:
        return load_yaml(path.read_text(encoding="utf-8")), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{path.name} cannot be read: {exc.__class__.__name__}."
    except ValueError as exc:
        return None, f"{path.name} is not valid YAML: {exc}"


def load_manifest(folder):
    folder = Path(folder).resolve()
    path = folder / MANIFEST
    if not path.is_file():
        raise ContractError(f"{MANIFEST} is missing.")
    data, problem = _read(path)
    found = [problem] if problem else _manifest_findings(data, folder)
    if found:
        raise ContractError(found[0])
    requires, setup, agents = data["requires"], data["setup"], data["agents"]
    workspace = data.get("workspace")
    if isinstance(workspace, dict):
        workspace = Workspace(workspace["name"], tuple(
            WorkspaceList(item["id"], item["label"], item["icon"], tuple(item["record_types"]))
            for item in workspace["lists"]))
    else:
        workspace = None

    def roles(listed):
        return tuple(role for role in listed if role not in RETIRED_ROLE_IDS)

    return Manifest(
        **{key: data[key] for key in ("contract", "id", "name", "summary", "version", "delivery")},
        platforms=tuple(data["platforms"]), requires_qorqbot=requires["qorqbot"],
        requires_extensions=tuple(requires.get("extensions", ())), factory=data.get("code", {}).get("factory"),
        setup_kind=setup["kind"],
        setup_fields=tuple(SetupField(item["id"], item["label"], item.get("secret", False))
                           for item in setup.get("fields", ())),
        agents_allowed=roles(agents["allowed"]), agents_on_after_setup=roles(agents.get("on_after_setup", ())),
        setup_guide=setup.get("guide"), setup_sign_in=setup.get("sign_in", False),
        setup_tools=tuple(setup.get("tools", ())), runs=data.get("runs"), workspace=workspace)


def skill_name(folder):
    return f"qorqut-plugin-{folder}"


def skill_names_of(sources):
    names = set()
    for kind, root, manifest in sources.values():
        try:
            data = load_yaml((root / manifest).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DomainError("invalid_configuration", f"Cannot read package manifest: {root / manifest}") from exc
        names.update(f"qorqut-{kind}-{entry['id']}" for entry in data.get("skills", ()))
    return frozenset(names)


@cache
def shipped_skill_names():
    path = APP / "package-sources.json"
    return skill_names_of(load_sources(APP.parents[1], config_path=path)) if path.is_file() else frozenset()


@cache
def core_tool_names():
    from qorqut.composition.catalog import builtin_registry
    registry = builtin_registry()
    names = {entry.name for entry in registry.entries()}
    names.update(alias for descriptor in registry.installed() for alias in descriptor.aliases)
    return frozenset(names)


def _code_findings(folder, ext_id):
    code = folder / "code"
    if not code.is_dir():
        return []
    found = [] if (code / "pyproject.toml").is_file() else ["`code/` has no pyproject.toml."]
    package = f"qorqut_{ext_id}"
    if not (code / package / "extension.py").is_file():
        found.append(f"`code/` has no {package}/extension.py.")
    return found


def _files(top):
    found = []
    for directory, dirs, names in os.walk(top):
        dirs.sort()
        found += [path for name in sorted(names) if not (path := Path(directory, name)).is_symlink()]
    return found


def _link_findings(folder):
    found = []
    for directory, dirs, names in os.walk(folder):
        dirs.sort()
        found += [f"{path.relative_to(folder).as_posix()} is a symbolic link, which an extension folder may not hold."
                  for name in sorted([*dirs, *names]) if (path := Path(directory, name)).is_symlink()]
    return found


def _skill_folders(plugin):
    skills = plugin / "skills"
    if not skills.is_dir() or skills.is_symlink():
        return []
    return sorted(path for path in skills.iterdir() if path.is_dir() and not path.is_symlink())


def _skill_findings(plugin, ext_id, shipped, core_tools):
    found = []
    say = found.append
    root = plugin.resolve()
    for folder in _skill_folders(plugin):
        where, managed = f"The skill {folder.name!r}", skill_name(folder.name)
        if folder.name != ext_id and not folder.name.startswith(ext_id + "-"):
            say(f"{where} must be named {ext_id!r}, or {ext_id!r} followed by '-' and more.")
        if managed in shipped:
            say(f"{where} gives the managed skill name {managed!r}, which a package that ships with Qorqbot already "
                "uses.")
        for path in _files(folder):
            name = path.relative_to(plugin).as_posix()
            in_skill = path.relative_to(folder).as_posix()
            if private_files.mode_of(path.stat(), mask=0o111):
                say(f"The skill file {name} is executable.")
            try:
                problem = skill_file_problem(name, artifact_file(root, name), in_skill=in_skill)
            except DomainError as exc:
                problem = exc.message
            if problem:
                say(f"The skill file {name} is refused: {problem}.")
        path = folder / "SKILL.md"
        if not path.is_file():
            say(f"{where} has no SKILL.md.")
            continue
        try:
            meta, problem = split_frontmatter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            say(f"{where} has a SKILL.md that cannot be read.")
            continue
        if problem or meta is None:
            say(f"{where} has no usable front matter in SKILL.md" + (f": {problem}." if problem else "."))
            continue
        own = []
        if set(meta) != {"name", "description", "read_for"}:
            own.append(f"{where} must have exactly the front matter lines name, description and read_for.")
        if "name" in meta and meta["name"] != managed:
            own.append(f"{where} must be named {managed!r} in its front matter.")
        if "description" in meta and not _text(meta["description"]):
            own.append(f"{where} has an empty description.")
        found += own
        for token in skill_gate_tools(meta.get("read_for")):
            shown = sorted(name for name in core_tools if skill_gate_covers(token, name))[:3]
            if shown:
                tools = ", ".join(shown[:-1]) + " and " + shown[-1] if len(shown) > 1 else shown[0]
                say(f"The skill `{folder.name}` names `{token}` in read_for, which also covers Qorqbot's own tools "
                    f"{tools}: name only this extension's tools.")
        problem = None if own else skill_metadata_problem(meta, managed, path.relative_to(plugin))
        if problem:
            say(f"{where} is refused as a managed skill: {problem}.")
    return found


def _folder_reader(plugin):
    root = plugin.resolve()

    def read(relative):
        target = (root / relative).resolve()
        if (target == root or root in target.parents) and target.is_file():
            return target.read_bytes()
        return None
    return read


def _list_file(read, name, kind):
    try:
        data = read(name)  # the layer's reader refuses some paths and sizes by raising
    except Exception as exc:
        return None, [f"{name} cannot be read: {exc.__class__.__name__}."]
    if data is None:
        return None, []
    try:
        value = load_yaml(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return None, [f"{name} cannot be read: {exc.__class__.__name__}."]
    except RecursionError:
        return None, [f"{name} cannot be read as a list: it is nested too deeply."]
    except ValueError as exc:
        return None, [f"{name} is not valid YAML: {exc}"]
    except Exception as exc:
        return None, [f"{name} cannot be read as a list: {exc.__class__.__name__}."]
    if not isinstance(value, list):
        return None, [f"{name} must be a list of {kind}."]
    return value, []


def _entries(read, name, kind, repeats, allowed, judge):
    """`judge(entry, label, problems, ids)` gives a builder of the entry."""
    items, found = _list_file(read, name, kind)
    ids, kept = [], []
    for label, entry, problems in _mappings(items or (), f"{name} entry", allowed, found):
        build = judge(entry, label, problems, ids)
        found += problems
        if not problems:
            kept.append(build())
    repeated = _repeated(ids)
    found += [f"{name} repeats {repeats} {item!r}." for item in repeated]
    return [entry for entry in kept if entry["id"] not in repeated], found


def _never_raises(name):
    """Editable copies: anything unforeseen is a finding."""
    def decorate(function):
        @wraps(function)
        def reader(read, *, extension_id):
            try:
                return function(read, extension_id=extension_id)
            except Exception as exc:
                return [], [f"{name} cannot be read: {exc.__class__.__name__}."]
        return reader
    return decorate


def _instruction_text(read, text, label, what):
    if text.startswith(("/", "\\")) or PurePosixPath(text).is_absolute() or Path(text).is_absolute():
        return None, [f"{label} has an absolute {what}."]
    relative = posixpath.normpath(text)
    if relative == ".." or relative.startswith("../"):
        return None, [f"{label} has a {what} that leaves the plugin directory."]
    named = f"{label} names the text file {text!r}, which"
    if not relative.startswith("instructions/"):
        return None, [f"{named} is not in instructions/."]
    try:
        data = read(relative)
    except Exception as exc:
        return None, [f"{named} cannot be read: {exc.__class__.__name__}."]
    if data is None:
        return None, [f"{named} does not exist in the plugin directory."]
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, [f"{named} is not UTF-8."]
    if not content.strip():
        return None, [f"{named} is empty."]
    if content.lstrip().startswith("<"):  # chat and hooks would read it as a system notice
        return None, [f"{named} begins with '<'; a text may not begin with a tag."]
    return content, []


@_never_raises("hooks.yaml")
def read_hooks(read, *, extension_id):
    """(entries, findings); faulty entries are left out and `text` is the file's content."""
    def judge(entry, label, problems, ids):
        say = problems.append
        if not _text(entry.get("id")):
            say(f"{label} needs an `id`.")
        else:
            ids.append(entry["id"])
            label = f"hooks.yaml entry {entry['id']!r}"
        at = entry.get("at")
        if at not in HOOK_POINTS:
            say(f"{label} must have `at` as start, owner_message, after_tool, stop or timed.")
        text = None
        if "text" not in entry:
            say(f"{label} needs `text`.")
        elif not _text(entry["text"]):
            say(f"{label} must have `text` as a path.")
        else:
            text, wrong = _instruction_text(read, entry["text"], label, "`text` path")
            problems.extend(wrong)
        if at == "after_tool" and "tools" not in entry:
            say(f"{label} is at after_tool and needs `tools`.")
        if "tools" in entry:
            if at != "after_tool":
                say(f"{label} has `tools`, which is allowed only at after_tool.")
            if not _names(entry["tools"], OPERATION_NAME):
                say(f"{label} must have `tools` as a non-empty list of tool names.")
        if at == "timed" and "every" not in entry:
            say(f"{label} is timed and needs `every`.")
        every = None
        if "every" in entry:
            if at != "timed":
                say(f"{label} has `every`, which is allowed only at timed.")
            match = _matches(EVERY, entry["every"])
            if not match or not match[1].strip("0"):
                say(f"{label} must have `every` as a whole number above zero and m, h or d, such as 7d.")
            else:
                try:
                    every = int(match[1]) * UNIT_SECONDS[match[2]]
                    timedelta(seconds=every)
                except (ValueError, OverflowError):
                    say(f"{label} has an `every` too long to be a length of time.")
        for key in ("if_used", "unless_used"):
            if key in entry:
                if at not in CONDITION_POINTS:
                    say(f"{label} has `{key}`, which is allowed only at after_tool and stop.")
                if entry[key] == []:
                    say(f"{label} has an empty `{key}`; name at least one tool, or leave `{key}` out.")
                elif not _names(entry[key], OPERATION_NAME, nonempty=False):
                    say(f"{label} must have `{key}` as a list of tool names.")
        used, unused = entry.get("if_used"), entry.get("unless_used")
        if _names(used, OPERATION_NAME, nonempty=False) and _names(unused, OPERATION_NAME, nonempty=False):
            for tool in sorted(set(used) & set(unused)):
                say(f"{label} names the tool {tool!r} in both `if_used` and `unless_used`.")
        return lambda: {"extension_id": extension_id, "id": entry["id"], "at": at, "text": text,
                        "tools": list(entry.get("tools", ())), "every_seconds": every,
                        "if_used": list(entry.get("if_used", ())), "unless_used": list(entry.get("unless_used", ()))}

    return _entries(read, "hooks.yaml", "entries", "the id", HOOK_KEYS, judge)


def read_guide(read, path):
    label = "`setup.guide`"
    if not _text(path):
        return None, [f"{label} must be the path of a text file under instructions/."]
    try:
        return _instruction_text(read, path, label, "path")
    except Exception as exc:
        return None, [f"{label} cannot be read: {exc.__class__.__name__}."]


@_never_raises("records.yaml")
def read_record_types(read, *, extension_id):
    """(types, findings); `values` is None unless an enum."""
    def judge(entry, label, problems, ids):
        say = problems.append
        if "id" not in entry:
            say(f"{label} needs an `id`.")
        elif not _matches(TYPE_ID, entry["id"]):
            say(f"{label} has an `id` that is not lowercase letters, digits and underscores.")
        else:
            ids.append(entry["id"])
            label = f"The record type {entry['id']!r}"
            if entry["id"] in TYPES:
                say(f"{label} has the name of one of Qorqbot's own types ({', '.join(TYPES)}).")
        if entry.get("based_on") not in RECORD_BASES:
            say(f"{label} must be based_on one of {', '.join(RECORD_BASES)}.")
        for key in ("label", "plural"):
            if not _text(entry.get(key)):
                say(f"{label} needs a non-empty `{key}`.")
        if "fields" in entry:
            problems.extend(_record_field_findings(entry["fields"], label))
        return lambda: {
            "extension_id": extension_id, **{key: entry[key] for key in ("id", "based_on", "label", "plural")},
            "fields": [{"id": item["id"], "label": item["label"], "type": item["type"],
                        "values": list(item["values"]) if item["type"] == "enum" else None}
                       for item in entry.get("fields", ())]}

    return _entries(read, "records.yaml", "record types", "the record type id", RECORD_KEYS, judge)


def _record_field_findings(fields, label):
    if not isinstance(fields, list):
        return [f"{label} must have `fields` as a list."]
    found, seen = [], []
    say = found.append
    for where, field, unknown in _mappings(fields, f"{label}, field", RECORD_FIELD_KEYS, found):
        found += unknown
        found += [f"{where} needs a non-empty `{key}`." for key in ("id", "label") if not _text(field.get(key))]
        if isinstance(field.get("id"), str):
            seen.append(field["id"])
        if _text(field.get("id")) and not field_name_accepted(field["id"]):
            say(f"{where} has the id {field['id']!r}, which Qorqbot does not accept as a custom field name.")
        problem = definition_problem({key: field[key] for key in ("type", "values") if key in field})
        if problem == "type":
            say(f"{where} must have `type` as one of {', '.join(FIELD_TYPES)}.")
        elif problem == "values":
            say(f"{where} is an enum and needs `values` as a non-empty list.")
    return found + [f"{label} repeats the field id {name!r}." for name in _repeated(seen)]


def _record_ids(folder, ext_id):
    types, _ = read_record_types(_folder_reader(folder / "plugin"), extension_id=ext_id)
    return {item["id"] for item in types}


def _workflow_files(plugin):
    root = plugin / "workflows"
    return _files(root) if root.is_dir() and not root.is_symlink() else []


def _workflow_findings(plugin, ext_id):
    paths = _workflow_files(plugin)
    entries = {f"{ext_id}/{folder.name}" for folder in _skill_folders(plugin)}
    entries |= {f"{ext_id}/{path.stem}" for path in paths if path.suffix == ".yaml"}
    ending = f"which is not '{ext_id}/' followed by a skill folder or workflow file name of this extension."
    found = []
    say = found.append
    for path in paths:
        name = path.relative_to(plugin).as_posix()
        where = f"The workflow file {name}"
        if path.suffix != ".yaml":
            say(f"{where} must end in .yaml.")
            continue
        data, problem = _read(path)
        if problem:
            say(f"{where}: {problem}")
            continue
        issues = schema_issues(data, WORKFLOW_SCHEMA) or workflow_semantic_issues(data)
        found += [f"{where} is not a valid workflow: {issue}." for issue in issues]
        if issues:
            continue
        if data["id"] != path.stem:
            say(f"{where} has the id {data['id']!r}, which must equal its file name without .yaml, {path.stem!r}.")
        run = data.get("run") or {}
        if "add_ref" in run and run["add_ref"] not in entries:
            say(f"{where}, `run`, has `add_ref` {run['add_ref']!r}, {ending}")
        for step in data["steps"]:
            found += [f"{where}, step {step['id']!r}, has `{key}` {ref!r}, {ending}"
                      for ref, _kind, key in step_ref_uses(step) if ref not in entries]
    return found


def _package_findings(folder):
    from qorqut import extension_package
    try:
        manifest = load_manifest(folder)
        snap = extension_package.snapshot(folder, manifest)
        if snap is None:
            return []
        files = read_snapshot(snap)
    except ContractError as exc:
        return [str(exc)]
    except AgenticError as exc:
        return [f"The plugin part cannot be made into an agentic-layer package: {exc.message}."]
    directory = import_dir(extension_package.package_id(manifest.id))
    empty = SimpleNamespace(prefix=None, legacy_nonempty=False, files={}, special={})
    catalog = load_catalog(OverlaySource(empty, {f"{directory}/{path}": data for path, (data, _mode) in files.items()}))
    return [f"The plugin part does not load in the agentic layer: {issue.message}." for issue in catalog.errors()]


def _manifest_data(folder):
    path = folder / MANIFEST
    return _read(path) if path.is_file() else (None, f"{MANIFEST} is missing.")


def _identity(folder):
    data, problem = _manifest_data(folder)
    return data["id"] if not problem and isinstance(data, dict) and isinstance(data.get("id"), str) else folder.name


def check_folder(folder, *, shipped=None,
                 core_tools=None):
    folder = Path(folder).resolve()
    if not folder.is_dir():
        return [f"{folder} is not a folder."]
    found = _link_findings(folder)
    if found:
        return found
    data, problem = _manifest_data(folder)
    found = [problem] if problem else _manifest_findings(data, folder)
    ext_id = _identity(folder)
    plugin = folder / "plugin"
    if not (folder / "README.md").is_file():
        found.append("README.md is missing at the top of the folder.")
    if not plugin.is_dir() and not (folder / "code").is_dir():
        found.append("The extension has neither a `plugin/` directory nor a `code/` directory.")
    found += _code_findings(folder, ext_id)
    setup = data.get("setup") if isinstance(data, dict) and not problem else None
    if isinstance(setup, dict) and _text(setup.get("guide")):
        found += (read_guide(_folder_reader(plugin), setup["guide"])[1] if plugin.is_dir() else
                  ["`setup.guide` names a text of the plugin part, but the folder has no `plugin/` directory."])
    if plugin.is_dir():
        found += _skill_findings(plugin, ext_id, shipped_skill_names() if shipped is None else shipped,
                                 core_tool_names() if core_tools is None else core_tools)
        found += read_hooks(_folder_reader(plugin), extension_id=ext_id)[1]
        found += read_record_types(_folder_reader(plugin), extension_id=ext_id)[1]
        found += _workflow_findings(plugin, ext_id)
    return found or _package_findings(folder)


def check_folders(folders, *, shipped=None,
                  core_tools=None):
    folders = [Path(folder).resolve() for folder in folders]
    names = Counter(folder.name for folder in folders)
    keyed = [(folder.name if names[folder.name] == 1 else str(folder), folder) for folder in folders]
    result = {key: check_folder(folder, shipped=shipped, core_tools=core_tools) for key, folder in keyed}
    ids, records = {}, {}
    for key, folder in keyed:
        linked = _link_findings(folder)
        ids[key] = folder.name if linked else _identity(folder)
        records[key] = set() if linked else _record_ids(folder, ids[key])
    for key, _ in keyed:
        for other, _ in keyed:
            if other == key:
                continue
            if ids[other] == ids[key]:
                result[key].append(f"The extension id {ids[key]!r} is also used by the folder {other!r}.")
            for record in sorted(records[key] & records[other]):
                result[key].append(f"The record type id {record!r} is also used by the extension {ids[other]!r}.")
    return result


@cache
def _names_tool():
    path = APP.parent / "tools" / "distribution" / "extension_names.py"
    if not path.is_file():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("extension_contract_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_findings(folder, names=None, sites=()):
    """`names` is the name-rules module; `sites` are unpacked dependency wheel folders."""
    from qorqut_operations.contracts import DomainError
    from qorqut.bootstrap.extension_tables import declared
    from qorqut.composition.extension_tables import contribution_of
    from qorqut.extension_registry import tables_note
    manifest = load_manifest(folder)
    names = names or _names_tool()
    if names is not None:
        taken = names.taken_prefix(manifest.id)  # no database name may start with <id>_
        if taken is not None:
            sentence = names.taken_sentence(manifest.id, taken)
        else:
            sentence = next((names.id_sentence(*pair) for pair in names.id_clashes([manifest.id])), None)
        if sentence is not None:
            return [sentence[0].upper() + sentence[1:]]
    if manifest.factory is None:
        return []
    row, finding = declared(folder, others=[str(site) for site in sites])
    if finding is not None:
        return [finding]
    if row is not None:
        try:
            contribution_of(row)
        except DomainError as exc:
            return [f"{tables_note(manifest.id, exc)} ({exc.message})"]
    return []


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    load = "--load" in arguments
    folders = [Path(item) for item in arguments if item != "--load"]
    if not folders:
        print("Usage: python -m qorqut.extension_contract [--load] <folder> [<folder> ...]", file=sys.stderr)
        return 2
    findings = check_folders(folders)
    if load:
        for folder, name in zip(folders, findings):
            if not findings[name]:
                findings[name] = load_findings(folder)
    for name, items in findings.items():
        for item in items:
            print(f"{name}: {item}")
    if load and _names_tool() is None:
        print(NAMES_NOT_CHECKED)
    print(f"Contract rules checked: {CHECKED}{'; ' + LOADED if load else ''}. "
          f"Not checked yet: rules {NOT_CHECKED_LOADED if load else NOT_CHECKED} of section 12.")
    return 1 if any(findings.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
