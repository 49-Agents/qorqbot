"""Sources without a remote. Every Git call here is read-only, and any drift from the plan needs a new plan."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .errors import ReleaseError, refuse, refuse_component
from .io import checked_path, normalized_path

HISTORY_REFS = {"qorqut-tables", "qorqut-history", "bazarlyk-history"}
BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
SHA = re.compile(r"[0-9a-f]{40}")
HEADS = "refs/heads/"
PROVENANCE = "local-integrated"
_FIELD = "local_integration"
_PLACEMENT = "sudo_artifact_placement"
_UNTOUCHED = {"provenance": PROVENANCE, "remote_verified": False, "git_mutated": False}


def _run(*argv):
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_COUNT"):
        env.pop(key, None)
    return subprocess.run(["git", *argv], env=env, capture_output=True, check=False)


def _git(repo, *args):
    result = _run("-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.hooksPath=/dev/null",
                  "-c", "core.fsmonitor=false", "-C", str(repo), *args)
    refuse(result.returncode, f"Local source verification failed: {args[0]}")
    return result.stdout.decode().strip()


def _resolved(repo, name):
    return _git(repo, "rev-parse", "--verify", "--quiet", name)


def _protected(branch):
    return branch in HISTORY_REFS | {"main", "master", "base"} or branch.endswith("/base")


def _valid_branch(branch):
    return (BRANCH.fullmatch(branch) is not None and not branch.startswith("-")
            and _run("check-ref-format", HEADS + branch).returncode == 0)


def _declared_branch(ref, field):
    refuse(not isinstance(ref, str) or not ref.startswith(HEADS), f"{field} must be a full {HEADS}<branch> ref")
    branch = ref[len(HEADS):]
    refuse(not _valid_branch(branch), f"{field} is not a valid Git branch ref: {ref!r}")
    refuse(_protected(branch), f"{field} may not name the protected branch {branch}")
    return branch


def _check_git_folders(repo, workspace):
    """The .git marker is read by hand, so that Git never runs on a repository that leads out of the workspace."""
    gitdir = checked_path(repo / ".git", workspace)
    if gitdir.is_file():
        marker = gitdir.read_text().strip()
        refuse(not marker.startswith("gitdir: "), "Invalid source worktree marker")
        gitdir = checked_path(os.path.abspath(repo / marker[8:]), workspace)
    common = gitdir
    if (gitdir / "commondir").exists():
        link = checked_path(gitdir / "commondir", workspace)
        common = checked_path(os.path.abspath(gitdir / link.read_text().strip()), workspace)
    objects = checked_path(common / "objects", workspace)
    refuse((objects / "info/alternates").exists(), "Local release sources must have independent object stores")


def local_source(selection, workspace):
    """Proves that the commit is merged into integrated_ref."""
    refuse(set(selection) != {"repository", "commit", "integrated_ref"},
           "A local component selects repository, exact commit and integrated_ref only")
    integrated_ref, commit = selection["integrated_ref"], selection["commit"]
    target = _declared_branch(integrated_ref, "integrated_ref")
    workspace = checked_path(workspace)
    refuse(not workspace.is_dir(), "The local release workspace must be an existing directory")
    repo = checked_path(selection["repository"], workspace)
    refuse(not isinstance(commit, str) or not SHA.fullmatch(commit), "Select a full source commit")
    _check_git_folders(repo, workspace)
    refuse(_git(repo, "remote"), "Local-only provenance cannot be used for a repository with remotes")
    refuse(_git(repo, "status", "--porcelain", "--untracked-files=all"), "Local release source must be clean")
    branch = _git(repo, "symbolic-ref", "--quiet", "HEAD")
    refuse(not branch.startswith(HEADS) or _protected(branch[len(HEADS):]),
           "Source must be on a dedicated, non-protected branch")
    refuse(branch == integrated_ref, f"the source branch must differ from {target}")
    refuse(_git(repo, "rev-parse", "HEAD") != commit or _git(repo, "merge-base", commit, integrated_ref) != commit,
           "Selected source must equal the frozen commit already merged into local integration")
    return {**selection, "branch": branch, "tree": _git(repo, "rev-parse", commit + "^{tree}"), **_UNTOUCHED}


def is_local(component):
    return _FIELD in component


def placement_enabled(component):
    recipe = component.get("deployment_recipe")
    return isinstance(recipe, dict) and recipe.get(_PLACEMENT) is True


def _source_ref(component):
    return component.get("source_ref") or component.get("branch") or "HEAD"


def _declaration(component):
    """The checked workspace root, integrated_ref and its branch."""
    identifier = component.get("id", "component")
    field, selection = f"{identifier}.{_FIELD}", component.get(_FIELD)
    refuse(not isinstance(selection, dict) or set(selection) != {"workspace_root", "integrated_ref"},
           f"{field} requires exactly workspace_root and integrated_ref")
    integrated_ref = selection["integrated_ref"]
    target = _declared_branch(integrated_ref, f"{field}.integrated_ref")
    rule = f"{identifier}: {_FIELD}"
    refuse(component.get("category") != "engine" or component.get("adapter", "independent-engine") != "independent-engine",
           f"{rule} is only supported for the engine category with the independent-engine adapter")
    refuse(component.get("target_branch") != target,
           f"{rule} requires target_branch {target} (the integrated_ref branch)")
    commit = component.get("source_commit")
    refuse(not isinstance(commit, str) or not SHA.fullmatch(commit), f"{rule} requires an explicit full source_commit")
    source_ref = _source_ref(component)
    leaf = source_ref.removeprefix(HEADS) if isinstance(source_ref, str) else ""
    refuse(source_ref != "HEAD" and (not _valid_branch(leaf) or _protected(leaf)),
           f"{rule} source_ref must name the dedicated source branch or HEAD")
    refuse(leaf == target, f"{rule} source_ref must differ from {target}")
    workspace = normalized_path(selection["workspace_root"], f"{field}.workspace_root")
    normalized_path(component.get("repository"), f"{identifier}.repository", workspace)
    return workspace, integrated_ref, target


def validate_component(component: dict[str, Any], installation: dict[str, Any]) -> None:
    if is_local(component):
        _declaration(component)
    recipe = component.get("deployment_recipe")
    if isinstance(recipe, dict) and _PLACEMENT in recipe:
        field = f"{component.get('id', 'component')}.deployment_recipe.{_PLACEMENT}"
        refuse(type(recipe[_PLACEMENT]) is not bool, f"{field} must be a boolean")
        refuse(not is_local(component), f"{field} is only supported with {_FIELD}")
        refuse(installation.get("host") != "localhost" or recipe.get("host") != "localhost",
               f"{field} requires installation.host and the recipe host to be localhost")


def _facts(component):
    """What the checkout proves now, under the names the plan freezes."""
    workspace, integrated_ref, target = _declaration(component)
    repository, commit = component["repository"], component["source_commit"]
    source = local_source({"repository": repository, "commit": commit, "integrated_ref": integrated_ref}, workspace)
    source_ref = _source_ref(component)
    refuse_component(component, _resolved(repository, source_ref + "^{commit}") != commit,
                     "source_ref no longer resolves to the selected source commit")
    tip, tree = (_resolved(repository, integrated_ref + kind) for kind in ("^{commit}", "^{tree}"))
    refuse_component(component, source["tree"] != tree, f"local {target} content differs from the selected source; "
                                                        "integrate exactly the source and create a new plan")
    return {"repository": repository, "source_ref": source_ref, "source_commit": commit, "source_tree": tree,
            "checked_out_branch": source["branch"].removeprefix(HEADS), "integrated_ref": integrated_ref,
            "target_branch": target, "base_commit": tip, "target_tree": tree, **_UNTOUCHED}


def resolve(component: dict[str, Any]) -> dict[str, Any]:
    return {**component, **_facts(component), "dirty": False, "adapter": "independent-engine"}


def verify_frozen(component: dict[str, Any]) -> dict[str, Any]:
    facts = _facts(component)
    for key, value in facts.items():
        refuse_component(component, component.get(key) != value, f"local {key} changed after planning; create a new plan")
    return facts


def merge_intent(component: dict[str, Any]) -> dict[str, Any]:
    facts = verify_frozen(component)
    return {"merged": False, "already_integrated": True, **_UNTOUCHED, "target": facts["target_branch"],
            "integrated_ref": facts["integrated_ref"], "source_branch": facts["checked_out_branch"],
            **{key: facts[key] for key in ("source_commit", "source_tree", "base_commit", "target_tree")},
            "merge_commit": facts["base_commit"]}


def merge_result(component: dict[str, Any], intent: dict[str, Any] | None) -> dict[str, Any]:
    expected = merge_intent(component)
    refuse_component(component, intent is not None and intent != expected,
                     "local merge intent no longer matches the frozen plan and current integration; create a new plan")
    return expected


def reconcile_merge(component: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
    try:
        result = merge_result(component, intent)
    except ReleaseError as exc:
        return {"safe_to_retry": False, "reason": f"local integration does not match the frozen plan: {exc}"}
    # external_effect replaces the "unknown" that the interrupted attempt recorded.
    return {"already_succeeded": True, "safe_to_retry": False, "external_effect": False, **result}


def reject_cleanup(component: dict[str, Any]) -> None:
    raise ReleaseError(f"{component['id']}: cleanup is unsupported for local-integrated sources; "
                       "the source checkout and worktree are retained")
