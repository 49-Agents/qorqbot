from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import sys
import uuid

from qorqut_agentic.util import load_yaml
from qorqut_operations.errors import DomainError

from .common import CLASS_ID, listing

CLASS_FILE = "class.yaml"
INSTRUCTIONS = "instructions.md"
MESSAGE_HOOK = "message-hook.md"
SKILLS = "skills"
LOADED_CLASSES = "loaded-classes"
LISTS = ("groups", "add", "remove")


@dataclass(frozen=True)
class ToolGrant:
    operational: str
    context: str
    web: str
    groups: tuple[str, ...] = ()
    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClassDef:
    id: str
    title: str
    description: str
    tools: ToolGrant
    instructions: str
    message_hook: str
    skills_dir: Path | None
    revision: str


class _Refused(Exception):
    pass


def load(root: Path) -> tuple[list[ClassDef], list[dict]]:
    classes, refused = [], []
    for folder in _folders(Path(root) / LOADED_CLASSES):
        try:
            classes.append(_class_of(folder))
        except _Refused as refusal:
            refused.append({"folder": folder.name, "reason": str(refusal)})
    return classes, refused


def get(root: Path, class_id: str) -> ClassDef:
    found = next((item for item in load(root)[0] if item.id == class_id), None)
    if found is None:
        raise DomainError("not_found", f"The class {class_id!r} is not loaded.")
    return found


def install(source: Path, root: Path) -> list[str]:
    """Copy the class folders of a checkout into ``root``, each replacing an earlier copy whole; the names copied."""
    source, target = Path(source), Path(root) / LOADED_CLASSES
    if not source.is_dir():
        raise DomainError("not_found", f"The classes checkout {source} is not a folder.")
    target.mkdir(parents=True, exist_ok=True)
    folders = [folder for folder in _folders(source) if (folder / CLASS_FILE).is_file()]
    for folder in folders:
        _replace(folder, target / folder.name)
    return [folder.name for folder in folders]


def _folders(parent: Path) -> list[Path]:
    return [entry for entry in listing(parent, (FileNotFoundError, NotADirectoryError))
            if not entry.name.startswith(".") and entry.is_dir() and not entry.is_symlink()]


def _class_of(folder: Path) -> ClassDef:
    try:
        data = load_yaml(_read(folder / CLASS_FILE))
    except ValueError as error:
        raise _Refused(f"{CLASS_FILE} is not valid YAML: {' '.join(str(error).split())}")
    if not isinstance(data, dict):
        raise _Refused(f"{CLASS_FILE} must be a mapping of fields.")
    for problem in _problems(data, folder.name):
        raise _Refused(problem)
    tools = {key: tuple(value) if key in LISTS else value for key, value in data.pop("tools").items()}
    texts = {"instructions": _read(folder / INSTRUCTIONS), "message_hook": _read(folder / MESSAGE_HOOK)}
    try:
        revision = _revision(folder)
    except OSError:
        raise _Refused("A file of the folder cannot be read.")
    skills = folder / SKILLS
    return ClassDef(**data, **texts, tools=ToolGrant(**tools), skills_dir=skills if skills.is_dir() else None,
                    revision=revision)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _Refused(f"{path.name} is missing.")
    except (OSError, UnicodeDecodeError):
        raise _Refused(f"{path.name} cannot be read.")


def _problems(data: dict, folder_name: str):
    for key in sorted(data.keys() - {"id", "title", "description", "tools"}):
        yield f"{CLASS_FILE} has the unknown field {key!r}."
    class_id = data.get("id")
    if not isinstance(class_id, str):
        yield f"{CLASS_FILE} needs the field 'id' as a string."
    elif not CLASS_ID.fullmatch(class_id):
        yield (f"The id {class_id!r} is not lowercase letters, digits and hyphens, starting with a letter, "
               "at most 63 characters.")
    elif class_id != folder_name:
        yield f"The folder name {folder_name!r} does not equal the id {class_id!r}."
    for key in ("title", "description"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            yield f"{CLASS_FILE} needs the field {key!r} as a non-empty string."
    tools = data.get("tools")
    if not isinstance(tools, dict):
        yield f"{CLASS_FILE} needs the field 'tools' as a mapping."
    for key in sorted(tools.keys() - set(ToolGrant.__dataclass_fields__)):
        yield f"'tools' has the unknown field {key!r}."
    for key, most in (("operational", "read"), ("context", "read"), ("web", "full")):
        if tools.get(key) not in ("none", most):
            yield f"tools.{key} must be 'none' or {most!r}."
    for key in LISTS:
        value = tools.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            yield f"tools.{key} must be a list of names."


def _revision(folder: Path):
    digest = hashlib.sha256()
    files = {path.relative_to(folder).as_posix(): path for path in folder.rglob("*") if path.is_file()}
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0" + files[name].read_bytes() + b"\0")
    return digest.hexdigest()


def _replace(source: Path, target: Path):
    """Copied beside the target and renamed into place, so a reader never sees half a class folder."""
    fresh, old = (target.with_name(f".{target.name}.{state}-{uuid.uuid4().hex}") for state in ("new", "old"))
    try:
        shutil.copytree(source, fresh, symlinks=True)
        if os.path.lexists(target):
            os.rename(target, old)
        os.rename(fresh, target)
    finally:
        for path in (old, fresh):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                with suppress(OSError):
                    path.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m qorqut.expert_agents.classes",
                                     description="Install the expert agent classes of a checkout into an installation.")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "install", help="Copy each class folder into <instance>/operations/expert-agents.")
    command.add_argument("checkout", type=Path, help="the folder that holds the class folders you install")
    command.add_argument("--instance-root", required=True, type=Path, help="the installation's root folder")
    options = parser.parse_args(argv)

    def problem(message, status):
        print(message, file=sys.stderr)
        return status

    if not options.instance_root.is_dir():
        return problem(f"The instance root {options.instance_root} is not a folder.", 2)
    root = options.instance_root / "operations" / "expert-agents"
    try:
        installed = install(options.checkout, root)
    except DomainError as error:
        return problem(error.message, 2)
    if not installed:
        return problem(f"No class folder was found in {options.checkout}.", 1)
    print(*installed, sep="\n")
    status = 0
    for refusal in load(root)[1]:
        status = problem(f"{refusal['folder']}: {refusal['reason']}", 1)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
