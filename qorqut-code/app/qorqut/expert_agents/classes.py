"""Expert agent classes: one folder per class, its checks, and the copy into an installation.

A class folder holds ``class.yaml`` (the definition), ``instructions.md`` (the whole instruction text), ``message-hook.md``
(the text given to the model with each owner message) and an optional ``skills/``. ``load`` reads the class folders of
``<root>/loaded-classes`` and returns the classes that are whole beside one ``{folder, reason}`` for each folder it
refused, so one broken class never hides the others. ``install`` copies the class folders of a checkout into that folder,
one folder at a time, replacing an earlier copy whole. Placeholders in the two text files are plain text here; the runtime
fills them in.

Run it as ``python -m qorqut.expert_agents.classes install <checkout> --instance-root <instance>``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

from qorqut_agentic.util import load_yaml
from qorqut_operations.errors import DomainError

CLASS_FILE = "class.yaml"
INSTRUCTIONS = "instructions.md"
MESSAGE_HOOK = "message-hook.md"
SKILLS = "skills"
# Below the installation's operations folder: the loaded classes, beside the sessions' index and work folders.
EXPERT_AGENTS = "expert-agents"
LOADED_CLASSES = "loaded-classes"

# The id of a class: the name of the class folder you install and of its folder in ``loaded-classes``.
CLASS_ID = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
# ``operational`` and ``context`` grant one layer; ``web`` is the client's own search and page reading.
LAYER_VALUES = ("none", "read")
WEB_VALUES = ("none", "full")
CLASS_KEYS = frozenset({"id", "title", "description", "tools"})
TOOL_KEYS = frozenset({"operational", "context", "web", "groups", "add", "remove"})
LIST_KEYS = ("groups", "add", "remove")


@dataclass(frozen=True)
class ToolGrant:
    """The tool grant of a class: one switch per layer, the named groups, and the single names added or left out."""

    operational: str
    context: str
    web: str
    groups: tuple[str, ...] = ()
    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClassDef:
    """One class, as its folder defines it. ``revision`` names the bytes of the folder the class was read from."""

    id: str
    title: str
    description: str
    tools: ToolGrant
    instructions: str
    message_hook: str
    skills_dir: Path | None
    revision: str


class _Refused(Exception):
    """A folder that cannot be a class, with the one sentence a person reads."""


def load(root: Path) -> tuple[list[ClassDef], list[dict]]:
    """The classes under ``<root>/loaded-classes``, and one ``{folder, reason}`` for each folder refused.

    A folder refused here is left out of the first list and never stops the others. A missing ``loaded-classes`` (an
    installation whose classes were not installed yet) means no class is loaded."""
    classes = []
    refused = []
    for folder in _folders(Path(root) / LOADED_CLASSES):
        try:
            classes.append(_read_class(folder))
        except _Refused as exc:
            refused.append({"folder": folder.name, "reason": str(exc)})
    return classes, refused


def get(root: Path, class_id: str) -> ClassDef:
    """The class ``class_id`` of ``root``; ``DomainError("not_found")`` when it is absent or not whole."""
    for class_def in load(root)[0]:
        if class_def.id == class_id:
            return class_def
    raise DomainError("not_found", f"The class {class_id!r} is not loaded.")


def install(source: Path, root: Path) -> list[str]:
    """Copy each class folder of ``source`` into ``<root>/loaded-classes``; return the folder names copied.

    A folder that is not a class (no ``class.yaml``) and a hidden folder (``.git``, a copy in progress) is left out. A
    class already installed is replaced whole, so a file that is gone from the checkout is gone from the installation."""
    source = Path(source)
    if not source.is_dir():
        raise DomainError("not_found", f"The classes checkout {source} is not a folder.")
    target = Path(root) / LOADED_CLASSES
    target.mkdir(parents=True, exist_ok=True)
    installed = []
    for folder in _folders(source):
        if not (folder / CLASS_FILE).is_file():
            continue
        _replace(folder, target / folder.name)
        installed.append(folder.name)
    return installed


def _folders(parent: Path) -> list[Path]:
    """The non-hidden folders under ``parent``, in name order; no folder when ``parent`` is absent or not a folder."""
    try:
        entries = sorted(parent.iterdir(), key=lambda entry: entry.name)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [entry for entry in entries
            if not entry.name.startswith(".") and entry.is_dir() and not entry.is_symlink()]


def _read_class(folder: Path) -> ClassDef:
    """The class of one folder, or ``_Refused`` with the first thing that keeps it from being one."""
    data = _yaml_mapping(folder / CLASS_FILE)
    findings = _findings(data, folder)
    if findings:
        raise _Refused(findings[0])
    tools = data["tools"]
    instructions = _text_file(folder / INSTRUCTIONS)
    message_hook = _text_file(folder / MESSAGE_HOOK)
    skills = folder / SKILLS
    try:
        revision = _revision(folder)
    except OSError:
        raise _Refused("A file of the folder cannot be read.")
    return ClassDef(
        id=data["id"],
        title=data["title"],
        description=data["description"],
        tools=ToolGrant(
            operational=tools["operational"],
            context=tools["context"],
            web=tools["web"],
            groups=tuple(tools.get("groups", ())),
            add=tuple(tools.get("add", ())),
            remove=tuple(tools.get("remove", ())),
        ),
        instructions=instructions,
        message_hook=message_hook,
        skills_dir=skills if skills.is_dir() else None,
        revision=revision,
    )


def _yaml_mapping(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _Refused(f"{path.name} is missing.")
    except (OSError, UnicodeDecodeError):
        raise _Refused(f"{path.name} cannot be read.")
    try:
        data = load_yaml(text)
    except ValueError as exc:
        raise _Refused(f"{path.name} is not valid YAML: {' '.join(str(exc).split())}")
    if not isinstance(data, dict):
        raise _Refused(f"{path.name} must be a mapping of fields.")
    return data


def _text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _Refused(f"{path.name} is missing.")
    except (OSError, UnicodeDecodeError):
        raise _Refused(f"{path.name} cannot be read.")


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _findings(data: Mapping, folder: Path) -> list[str]:
    """The ways the fields of ``class.yaml`` keep the folder from being a class; the first one is the reason given."""
    found = [f"{CLASS_FILE} has the unknown field {key!r}." for key in sorted(set(data) - CLASS_KEYS)]
    class_id = data.get("id")
    if not isinstance(class_id, str):
        found.append(f"{CLASS_FILE} needs the field 'id' as a string.")
    else:
        if not CLASS_ID.fullmatch(class_id):
            found.append(f"The id {class_id!r} is not lowercase letters, digits and hyphens, starting with a letter, "
                         "at most 63 characters.")
        if class_id != folder.name:
            found.append(f"The folder name {folder.name!r} does not equal the id {class_id!r}.")
    for key in ("title", "description"):
        if not _text(data.get(key)):
            found.append(f"{CLASS_FILE} needs the field {key!r} as a non-empty string.")
    tools = data.get("tools")
    if not isinstance(tools, dict):
        found.append(f"{CLASS_FILE} needs the field 'tools' as a mapping.")
        return found
    found.extend(f"'tools' has the unknown field {key!r}." for key in sorted(set(tools) - TOOL_KEYS))
    for key in ("operational", "context"):
        if tools.get(key) not in LAYER_VALUES:
            found.append(f"tools.{key} must be 'none' or 'read'.")
    if tools.get("web") not in WEB_VALUES:
        found.append("tools.web must be 'none' or 'full'.")
    for key in LIST_KEYS:
        value = tools.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            found.append(f"tools.{key} must be a list of names.")
    return found


def _revision(folder: Path) -> str:
    """The sha256 of the folder's files, names and bytes in name order, so a changed class has a changed revision."""
    digest = hashlib.sha256()
    files = sorted((item for item in folder.rglob("*") if item.is_file()),
                   key=lambda item: item.relative_to(folder).as_posix())
    for path in files:
        digest.update(path.relative_to(folder).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _replace(source: Path, target: Path) -> None:
    """Copy ``source`` over ``target`` whole: the copy is made beside it and renamed into place, so a reader of the
    installation never sees half a class folder."""
    fresh = target.parent / f".{target.name}.new-{uuid.uuid4().hex}"
    try:
        shutil.copytree(source, fresh, symlinks=True)
        if os.path.lexists(target):
            old = target.parent / f".{target.name}.old-{uuid.uuid4().hex}"
            os.rename(target, old)
            try:
                os.rename(fresh, target)
            finally:
                _remove(old)
        else:
            os.rename(fresh, target)
    finally:
        _remove(fresh)


def _remove(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m qorqut.expert_agents.classes",
                                     description="Install the expert agent classes of a checkout into an installation.")
    commands = parser.add_subparsers(dest="command", required=True)
    installing = commands.add_parser("install", help="Copy each class folder into <instance>/operations/expert-agents.")
    installing.add_argument("checkout", type=Path, help="the folder that holds the class folders you install")
    installing.add_argument("--instance-root", required=True, type=Path, help="the installation's root folder")
    arguments = parser.parse_args(argv)
    if not arguments.instance_root.is_dir():
        print(f"The instance root {arguments.instance_root} is not a folder.", file=sys.stderr)
        return 2
    root = arguments.instance_root / "operations" / EXPERT_AGENTS
    try:
        installed = install(arguments.checkout, root)
    except DomainError as exc:
        print(exc.message, file=sys.stderr)
        return 2
    if not installed:
        print(f"No class folder was found in {arguments.checkout}.", file=sys.stderr)
        return 1
    for class_id in installed:
        print(class_id)
    refused = load(root)[1]
    for item in refused:
        print(f"{item['folder']}: {item['reason']}", file=sys.stderr)
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main())