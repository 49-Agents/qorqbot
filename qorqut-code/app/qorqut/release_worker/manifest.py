from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

from . import local_integration, session_backup
from .errors import ReleaseError, UnsupportedAdapter, refuse
from .io import digest
from .local_integration import BRANCH, HISTORY_REFS, SHA

try:
    import yaml
except ImportError:
    yaml = None

ADAPTERS = {
    "role": "immutable-package",
    "plugin": "immutable-package",
    "engine": "independent-engine",
    "documentation": "documentation",
    "library": "source-library",
    "outreach": "independent-engine",
}
SHELL_SYNTAX = {";", "&&", "||", "|", ">", "<"}
_ENGINE_COMMANDS = ("deploy_command", "health_command", "inspect_command")
_ENGINE_RECIPE = {"service", "release_root", "health", "backup", "configuration", "receipt_path", *_ENGINE_COMMANDS}

_SECRET_WORDS = "token|secret|password|passwd|api[-_]?key|authorization|cookie|credential"
_SECRET_OPTION = re.compile(rf"(?:--?|/)[A-Za-z0-9_-]*(?:{_SECRET_WORDS}|private[-_]?key)[A-Za-z0-9_-]*(?:=.*)?", re.I)
_REFERENCE_OPTION = re.compile(r"(?:^|[-_])(?:file|path|env|fd|descriptor)$", re.I)
_SECRET_ARGUMENTS = [(re.compile(pattern, re.I), problem) for pattern, problem in (
    (r"(?:^|[\s,])(?:authorization|proxy-authorization|cookie):\s*\S+",
     "contains a literal authorization header; use a credential-file reference"),
    (r"^[A-Z][A-Z0-9+.-]*://[^/\s:@]+:[^@\s]+@", "contains credentials embedded in a URI; use a credential-file reference"),
    (rf"^(?:{_SECRET_WORDS})\s*=\s*.+$", "contains a literal credential assignment"),
)]


def _load_object(path):
    try:
        raw = path.read_text()
        value = yaml.safe_load(raw) if yaml and path.suffix in {".yaml", ".yml"} else json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"cannot read manifest {path}: {exc}") from exc
    refuse(not isinstance(value, dict), f"manifest must be an object: {path}")
    return value


def _git(repo, *args):
    try:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.STDOUT).strip()
    except subprocess.CalledProcessError as exc:
        raise ReleaseError(f"git query failed for {repo}: {exc.stdout.strip()[-400:]}") from exc


def is_repository_path(value):
    return isinstance(value, str) and value != "" and not Path(value).is_absolute() and ".." not in Path(value).parts


def _check_argv(value, field):
    refuse(not isinstance(value, list) or not value or any(not isinstance(item, str) or not item for item in value),
           f"{field} must be a non-empty direct argv list")
    refuse(not SHELL_SYNTAX.isdisjoint(value), f"{field} must not contain shell syntax")


def _check_no_secrets(command, field):
    refuse(not isinstance(command, list), f"{field} must be a direct argv list")
    _check_argv(command, field)
    for item in command:
        if _SECRET_OPTION.fullmatch(item):
            option = item.split("=", 1)[0]
            refuse(not _REFERENCE_OPTION.search(option), f"{field} contains a literal credential option {option}; "
                                                         "use an explicit *-file, *-env or *-fd reference")
            continue
        for pattern, problem in _SECRET_ARGUMENTS:
            refuse(pattern.search(item), f"{field} {problem}")


def _check_declared(commands, field):
    refuse(commands is not None and not isinstance(commands, list), f"{field} must be a list of commands")
    for index, command in enumerate(commands or ()):
        place = f"{field}[{index}]"
        if isinstance(command, dict):
            command = command.get("command")
        if isinstance(command, str):
            try:
                command = shlex.split(command)
            except ValueError as exc:
                raise ReleaseError(f"{place} is not a valid command") from exc
        _check_no_secrets(command, place)


def _check_all_commands(value):
    """Plans are stored unredacted, so no command may carry a credential."""
    installation = value.get("installation", {})
    if isinstance(installation, dict) and "quiescence_command" in installation:
        _check_no_secrets(installation["quiescence_command"], "installation.quiescence_command")
    for section, key in (("checks", "command"), ("configuration_requirements", "check")):
        items = value.get(section, [])
        for index, item in enumerate(items if isinstance(items, list) else ()):
            if isinstance(item, dict) and key in item:
                _check_no_secrets(item[key], f"{section}[{index}].{key}")
    for component in value.get("components", []):
        if not isinstance(component, dict):
            continue
        identifier = component.get("id", "component")
        for key in ("tests", "build", "checks"):
            _check_declared(component.get(key), f"{identifier}.{key}")
        for name in ("deployment_recipe", "adoption_recipe", "recovery_recipe"):
            recipe = component.get(name)
            for key, command in recipe.items() if isinstance(recipe, dict) else ():
                if key in {"command", "check"} or key.endswith("_command"):
                    _check_no_secrets(command, f"{identifier}.{name}.{key}")


def _check_release_checks(checks):
    refuse(checks is not None and not isinstance(checks, list),
           "checks must be a list of executable commands or descriptive notes")
    for index, item in enumerate(checks or ()):
        field = f"checks[{index}]"
        refuse(not isinstance(item, dict), f"{field} must explicitly be {{command: [...]}} or {{note: ...}}")
        refuse(("command" in item) == ("note" in item), f"{field} must contain exactly one of command or note")
        if "command" in item:
            _check_argv(item["command"], f"{field}.command")
        else:
            refuse(not isinstance(item["note"], str) or not item["note"].strip(), f"{field}.note must be a non-empty string")


def _check_requirements(requirements):
    refuse(requirements is not None and not isinstance(requirements, list),
           "configuration_requirements must be a list of executable requirements")
    for index, item in enumerate(requirements or ()):
        field = f"configuration_requirements[{index}]"
        refuse(not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip(),
               f"{field} must name an executable configuration requirement")
        _check_argv(item.get("check"), f"{field}.check")


def _targets(command, placeholder):
    return isinstance(command, list) and any(placeholder in str(item) for item in command)


def check_engine_recipe(label, recipe):
    refuse(not isinstance(recipe, dict),
           f"{label}: independent engine needs deployment_recipe; dashboard host is not inferred", UnsupportedAdapter)
    missing = sorted(_ENGINE_RECIPE - set(recipe))
    refuse(missing, f"{label}: engine recipe is missing {missing}", UnsupportedAdapter)
    for field in _ENGINE_COMMANDS:
        refuse(not _targets(recipe[field], "{release}"),
               f"{label}: deployment_recipe.{field} must explicitly target {{release}}", UnsupportedAdapter)


def _check_component(component, installation, seen):
    refuse(not isinstance(component, dict), "each component must be an object")
    identifier, category = component.get("id"), component.get("category")
    refuse(not isinstance(identifier, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,95}", identifier),
           "component id must be lowercase and stable")
    refuse(identifier in seen, f"duplicate component id: {identifier}")
    seen.add(identifier)
    refuse(category not in ADAPTERS, f"unsupported component category {category!r} for {identifier}")
    refuse(not component.get("repository"), f"component {identifier} has no repository path")
    if "experience_binding" in component:
        from .experience_binding import validate_selection
        validate_selection(component["experience_binding"], component, installation)
    refuse("unchanged" in component,
           f"{identifier}.unchanged is not supported; every component is merged or built from its exact commit")
    target = component.get("target_branch", "main")
    refuse(not target or not BRANCH.fullmatch(target) or target.startswith("-"),
           f"invalid {identifier}.target_branch: {target!r}")
    refuse(target.removeprefix("refs/heads/") in HISTORY_REFS,
           f"{identifier}.target_branch names a protected/non-task ref: {target}")
    adapter = component.get("adapter", ADAPTERS[category])
    refuse(adapter not in set(ADAPTERS.values()),
           f"component {identifier}: adapter recipe {adapter!r} is not registered", UnsupportedAdapter)
    local_integration.validate_component(component, installation)
    if category in {"engine", "outreach"}:
        check_engine_recipe(f"component {identifier}", component.get("deployment_recipe"))
    dependencies = component.get("dependencies", [])
    refuse(not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies),
           f"{identifier}.dependencies must be a list of component ids")
    configuration = component.get("configuration", {})
    refuse(not isinstance(configuration, dict), f"{identifier}.configuration must be an object")
    for key in configuration:
        refuse(re.search(r"token|secret|password|credential|private[_-]?key", key, re.I),
               f"{identifier}.configuration may name secret requirements but not {key}")
    outputs = component.get("build_outputs", [])
    refuse(not isinstance(outputs, list), f"{identifier}.build_outputs must be a list")
    refuse(any(not is_repository_path(item.get("path") if isinstance(item, dict) else item) for item in outputs),
           f"{identifier}.build_outputs must contain repository-relative paths")
    checks = component.get("checks", [])
    refuse(not isinstance(checks, list), f"{identifier}.checks must be a list of direct commands")
    for index, check in enumerate(checks):
        field = f"{identifier}.checks[{index}]"
        if isinstance(check, dict):
            _check_argv(check.get("command"), f"{field}.command")
        else:
            refuse(not isinstance(check, str) or not check.strip(), f"{field} must be a command")


def _check_adoption(selection, by_id):
    refuse(not isinstance(selection, dict) or not isinstance(selection.get("component"), str),
           "each adoption selection must name a component")
    identifier, agents = selection["component"], selection.get("agents")
    component = by_id.get(identifier, {})
    refuse(component.get("category") not in {"role", "plugin"},
           f"adoption selection must target a role or plugin: {identifier}")
    refuse(not isinstance(agents, list) or not agents or any(not isinstance(agent, str) for agent in agents),
           f"adoption selection for {identifier} must name selected agents")
    recipe = component.get("adoption_recipe")
    refuse(not isinstance(recipe, dict), f"component {identifier}: canonical package publication/adoption is unsupported "
                                         "without an explicit adoption_recipe", UnsupportedAdapter)
    missing = sorted({"command", "receipt_path", "release_root"} - set(recipe))
    refuse(missing, f"component {identifier}: adoption_recipe is missing {missing}", UnsupportedAdapter)
    refuse(not _targets(recipe["command"], "{artifact}"),
           f"component {identifier}: adoption_recipe.command must explicitly target {{artifact}}", UnsupportedAdapter)


def validate_manifest(value: dict[str, Any]) -> dict[str, Any]:
    refuse(value.get("schema_version") != 1, f"unsupported release manifest schema: {value.get('schema_version')!r}")
    release_id, installation = value.get("release_id"), value.get("installation")
    refuse(not isinstance(release_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,95}", release_id),
           "release_id must be lowercase kebab-case, at most 96 characters")
    refuse(not isinstance(installation, dict) or not installation.get("id"), "installation.id is required")
    lock_path = installation.get("lock_path")
    refuse(lock_path is not None and (not isinstance(lock_path, str) or not Path(lock_path).is_absolute()),
           "installation.lock_path must be an absolute destination path")
    if "session_backup" in installation:
        session_backup.validate_backup_selection(installation["session_backup"])
    migration = value.get("migration", {})
    refuse(not isinstance(migration, dict), "migration must be an object")
    refuse(migration.get("required"), "required migrations are not supported by release-worker; "
           "execute a separately reviewed migration lifecycle before planning deployment", UnsupportedAdapter)
    _check_release_checks(value.get("checks"))
    _check_requirements(value.get("configuration_requirements"))
    components, adoption = value.get("components"), value.get("adoption", [])
    refuse(not isinstance(components, list) or not components, "components must be a non-empty list")
    ids = set()
    for component in components:
        _check_component(component, installation, ids)
    for component in components:
        unknown = sorted(set(component.get("dependencies", [])) - ids)
        refuse(unknown, f"{component['id']} depends on unknown component(s): {unknown}")
    refuse(adoption is not None and not isinstance(adoption, list), "adoption must be a list of explicit selections")
    for selection in adoption:
        _check_adoption(selection, {component["id"]: component for component in components})
    _check_all_commands(value)
    return value


def dependency_order(components, cycle):
    """Level by level, each in the given order; cycle begins the message when that is impossible."""
    remaining = {item["id"]: set(item.get("dependencies", [])) for item in components}
    ordered = []
    while remaining:
        ready = [identifier for identifier, needs in remaining.items() if not needs]
        refuse(not ready, f"{cycle}: {sorted(remaining)}")
        ordered += ready
        remaining = {identifier: needs.difference(ready) for identifier, needs in remaining.items() if needs}
    by_id = {item["id"]: item for item in components}
    return [by_id[identifier] for identifier in ordered]


def _check_sidecar(repo, component):
    from .experience_binding import contract_format
    shown = subprocess.run(["git", "-C", str(repo), "show", f"{component['source_commit']}:experiences/contract.json"],
                           capture_output=True, check=False)
    refuse(shown.returncode
           or hashlib.sha256(shown.stdout).hexdigest() != component["experience_binding"]["contract_sha256"],
           "experience sidecar hash does not match the frozen source commit")
    try:
        contract = json.loads(shown.stdout)
    except ValueError:
        raise ReleaseError("experience sidecar at source commit is invalid") from None
    contract_format(contract, component["id"], "unsupported experience sidecar at source commit")


def resolve_component(component: dict[str, Any]) -> dict[str, Any]:
    if local_integration.is_local(component):
        return local_integration.resolve(component)
    identifier, repo = component["id"], Path(component["repository"]).expanduser().resolve()
    refuse(not (repo / ".git").exists() and not (repo / "HEAD").exists(),
           f"component {identifier} repository is not a Git checkout: {repo}")
    source_ref = component.get("source_ref") or component.get("branch") or "HEAD"
    refuse(str(source_ref).removeprefix("refs/heads/").removeprefix("refs/remotes/origin/") in HISTORY_REFS,
           f"{identifier}: system data-history ref is not a development source")
    commit = component.get("source_commit")
    refuse(commit and not SHA.fullmatch(commit), f"{identifier}.source_commit must be a full 40-character SHA")
    commit = commit or _git(repo, "rev-parse", source_ref)
    refuse(not SHA.fullmatch(commit), f"could not resolve an exact source commit for {identifier}")
    target = component.get("target_branch", "main")
    try:
        base = _git(repo, "rev-parse", f"refs/remotes/origin/{target}")
    except ReleaseError:
        base = _git(repo, "rev-parse", target)
    resolved = {
        **component,
        "repository": str(repo),
        "source_ref": source_ref,
        "source_commit": commit,
        "target_branch": target,
        "base_commit": base,
        "dirty": bool(_git(repo, "status", "--porcelain")),
        "checked_out_branch": _git(repo, "branch", "--show-current"),
        "adapter": component.get("adapter", ADAPTERS[component["category"]]),
    }
    if "experience_binding" in resolved:
        _check_sidecar(repo, resolved)
    return resolved


def plan_manifest(value: dict[str, Any]) -> dict[str, Any]:
    validate_manifest(value)
    adoption = value.get("adoption", [])
    selections = {item["component"]: {"adoption": item} for item in adoption}
    by_name = sorted(value["components"], key=lambda item: item["id"])
    components = [{**resolve_component(item), **selections.get(item["id"], {})}
                  for item in dependency_order(by_name, "component dependency cycle")]
    plan = {
        "schema_version": 1,
        "release_id": value["release_id"],
        "installation": value["installation"],
        "installation_digest": digest(value["installation"]),
        "components": components,
        "execution_order": [item["id"] for item in components],
        "checks": value.get("checks", []),
        "migration": value.get("migration", {}),
        "recovery": value.get("recovery", {}),
        "configuration_requirements": value.get("configuration_requirements", []),
        "adoption": adoption,
        "created_from": value.get("source_file"),
    }
    return {**plan, "plan_digest": digest(plan)}


def load_manifest(path: Path) -> dict[str, Any]:
    return validate_manifest({**_load_object(path), "source_file": str(path.resolve())})


def load_plan(path: Path) -> dict[str, Any]:
    plan = _load_object(path)
    expected = plan.pop("plan_digest", None)
    refuse(not expected or digest(plan) != expected, f"frozen plan digest is invalid: {path}")
    refuse(plan.get("installation_digest") != digest(plan.get("installation", {})),
           f"frozen installation configuration digest is invalid: {path}")
    _check_all_commands(plan)
    return {**plan, "plan_digest": expected}
