from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

from . import local_integration
from .errors import ReleaseError, explained, refuse, refuse_component
from .local_integration import HEADS, HISTORY_REFS

_ORIGIN = "refs/remotes/origin/"
_PRIMARY = "refusing to remove the primary checkout or bare repository"


def _run(repo, *args, **options):
    return subprocess.run(["git", "-C", str(repo), *args], check=False, **options)


def _git(repo, *args, check=True):
    result = _run(repo, *args, text=True, capture_output=True)
    refuse(check and result.returncode, f"git command failed ({result.returncode}): {' '.join(args[:3])}")
    return result.stdout.strip()


def _is_ancestor(repo, commit, ref):
    return _run(repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0


def _protected(branch):
    return branch.removeprefix(HEADS).removeprefix(_ORIGIN) in HISTORY_REFS | {"main", "master"}


def _same_tree(repo, first, second):
    return _git(repo, "rev-parse", f"{first}^{{tree}}") == _git(repo, "rev-parse", f"{second}^{{tree}}")


def _merge_state(component):
    """The repository and the inputs of the merge after a fetch."""
    repo, branch, target = Path(component["repository"]), component.get("checked_out_branch"), component["target_branch"]
    refuse_component(component, not branch or _protected(branch) or branch in {"HEAD", target},
                     "merge requires a dedicated development branch")
    refuse_component(component, _git(repo, "status", "--porcelain"), "worktree is dirty")
    _git(repo, "fetch", "origin", target, branch)
    inputs = {"target": target, "source_branch": branch, "source_commit": _git(repo, "rev-parse", "HEAD"),
              "base_commit": _git(repo, "rev-parse", _ORIGIN + target)}
    return repo, inputs


def _pushed_tip(repo, inputs):
    return _git(repo, "rev-parse", _ORIGIN + inputs["source_branch"], check=False)


def _changed(component, inputs):
    return any(inputs[key] != component[key] for key in ("source_commit", "base_commit"))


def prepare_merge(component: dict[str, Any], *, confirm: bool) -> dict[str, Any]:
    refuse(not confirm, "merge requires --confirm-merge after a recorded merge authorization")
    if local_integration.is_local(component):
        return local_integration.merge_intent(component)
    repo, inputs = _merge_state(component)
    head, base = inputs["source_commit"], inputs["base_commit"]
    refuse_component(component, _changed(component, inputs), "tested source/base changed; integrate and retest")
    refuse_component(component, _pushed_tip(repo, inputs) != head, "development branch is not pushed at the tested commit")
    if _is_ancestor(repo, head, base):
        refuse_component(component, not _same_tree(repo, head, base),
                         "already-merged source differs from current target; re-plan against current content")
        return {"merge_commit": base, "already_merged": True, **inputs}
    refuse_component(component, not _is_ancestor(repo, base, head), "tested branch is not based on tested target")
    message = f"Merge {inputs['source_branch']} into {inputs['target']}"
    return {"merge_commit": _git(repo, "commit-tree", f"{head}^{{tree}}", "-p", base, "-p", head, "-m", message), **inputs}


def _refuse_local(component, intent):
    refuse_component(component, intent.get("provenance") == local_integration.PROVENANCE,
                     "local integration evidence cannot be used by a remote-backed component")


def merge_component(component: dict[str, Any], *, confirm: bool, intent: dict[str, Any] | None = None) -> dict[str, Any]:
    refuse(not confirm, "merge requires --confirm-merge after a recorded merge authorization")
    if local_integration.is_local(component):
        return local_integration.merge_result(component, intent)
    if intent is None:
        intent = prepare_merge(component, confirm=confirm)
    _refuse_local(component, intent)
    commit, (repo, inputs) = intent.get("merge_commit"), _merge_state(component)
    head, base, target = inputs["source_commit"], inputs["base_commit"], inputs["target"]
    pushed = _pushed_tip(repo, inputs)
    refuse_component(component, commit is None or any(intent.get(key) != value for key, value in inputs.items())
                     or _changed(component, inputs), "merge inputs changed after the merge intent was recorded")
    refuse_component(component, pushed != head, "development branch is not pushed at the tested commit")
    if intent.get("already_merged"):
        refuse_component(component, commit != base or not _is_ancestor(repo, head, base) or not _same_tree(repo, head, base),
                         "already-merged source is not the frozen target content")
        return {"merged": False, **intent}
    refuse_component(component, not _is_ancestor(repo, base, head), "tested branch is not based on tested target")
    refuse_component(component, _run(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode,
                     "recorded merge commit object is unavailable; reconcile before retrying")
    push = _run(repo, "push", "origin", f"{commit}:{HEADS}{target}", text=True, capture_output=True)
    refuse_component(component, push.returncode, "target moved or push failed; no force update was attempted")
    _git(repo, "fetch", "origin", target)
    refuse_component(component, _git(repo, "rev-parse", _ORIGIN + target) != commit,
                     "remote target did not land the exact merge commit")
    return {"merged": True, **intent}


def reconcile_merge(component: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
    if local_integration.is_local(component):
        return local_integration.reconcile_merge(component, intent)
    _refuse_local(component, intent)
    repo = Path(component["repository"])
    target = str(intent.get("target", component.get("target_branch", "")))
    commit = str(intent.get("merge_commit", ""))
    if not target or not commit:
        return {"safe_to_retry": False, "reason": "merge intent is incomplete"}
    _git(repo, "fetch", "origin", target)
    tip = _git(repo, "rev-parse", _ORIGIN + target)
    observed = {"remote_target": tip, "merge_commit": commit}
    if tip == commit or _is_ancestor(repo, commit, tip):
        return {"already_succeeded": True, "safe_to_retry": False, **observed}
    if tip == str(intent.get("base_commit", "")):
        return {"safe_to_retry": True, **observed, "reason": "remote target is still the recorded base"}
    return {"safe_to_retry": False, **observed, "reason": "remote target advanced without the recorded merge commit"}


def _owning_repository(repo):
    """Where the branches and worktrees of repo are kept: a bare repository, or else the primary checkout."""
    common = (repo / _git(repo, "rev-parse", "--git-common-dir")).resolve()
    if _git(common, "rev-parse", "--is-bare-repository") == "true":
        return common
    refuse(common.name != ".git", f"unsupported Git layout for {repo}: {common} is neither bare nor a checkout's .git")
    return common.parent


def _check_owner(component, common):
    refuse_component(component, _owning_repository(common) != common.resolve(),
                     f"{common} is no longer the repository that owns the cleanup worktree")


def _in_fetched_target(repo, commit, target):
    # A bare clone has no refspec that updates the tracking ref, so it is spelled out.
    _git(repo, "fetch", "origin", f"+{HEADS}{target}:{_ORIGIN}{target}")
    return _is_ancestor(repo, commit, _ORIGIN + target)


def _worktrees(common):
    return [dict(line.partition(" ")[::2] for line in block.splitlines())
            for block in _git(common, "worktree", "list", "--porcelain").split("\n\n") if block]


def _registered(common, worktree):
    """HEAD and branch under which the repository lists the worktree."""
    for entry in _worktrees(common):
        if Path(entry.get("worktree", "")).resolve() == worktree.resolve():
            return entry.get("HEAD"), entry.get("branch", "").removeprefix(HEADS)
    raise ReleaseError(f"worktree is no longer registered with its Git repository: {worktree}")


def _remote_tip(common, branch):
    result = _run(common, "ls-remote", "--exit-code", "origin", HEADS + branch, text=True, capture_output=True)
    if result.returncode == 2:
        return None
    refuse(result.returncode, f"could not inspect remote branch {branch}: {result.stderr.strip()[-400:]}")
    lines = result.stdout.splitlines()
    refuse(len(lines) != 1 or len(lines[0].split()) < 2, f"remote branch {branch} returned an invalid tip")
    return lines[0].split()[0]


def _delete_local_branch(component, common, intent):
    """Unlike git branch -d, this asks whether the approved tip is in origin's target, not in some local HEAD."""
    branch, head = str(intent["branch"]), str(intent["head"])
    target, ref = str(intent.get("target") or component["target_branch"]), HEADS + branch
    refuse_component(component, _git(common, "rev-parse", "--verify", "--quiet", ref, check=False) != head,
                     f"local branch {branch} moved after cleanup was approved; it was kept")
    checked_out = [entry.get("branch") for entry in _worktrees(common)]
    refuse_component(component, ref in [*checked_out, _git(common, "symbolic-ref", "--quiet", "HEAD", check=False)],
                     f"local branch {branch} is still checked out; it was kept")
    refuse_component(component, not _in_fetched_target(common, head, target),
                     f"local branch {branch} is not merged into origin/{target}; it was kept")
    _git(common, "update-ref", "-d", ref, head)


def _check_worktree(component, intent):
    worktree, common = Path(str(intent["worktree"])), Path(str(intent["common_repo"]))
    branch, head = str(intent["branch"]), intent.get("head")
    refuse_component(component, not isinstance(head, str) or not head, "cleanup intent has no recorded HEAD")
    if not worktree.exists():
        return
    refuse_component(component, worktree.resolve() == common.resolve(), _PRIMARY)
    refuse_component(component, _owning_repository(worktree) != common.resolve(),
                     f"cleanup worktree no longer belongs to {common}")
    registered_head, registered_branch = _registered(common, worktree)
    branches = {registered_branch, _git(worktree, "branch", "--show-current")}
    heads = {registered_head, _git(worktree, "rev-parse", "HEAD")}
    refuse_component(component, branches != {branch}, f"cleanup worktree branch changed from {branch!r}")
    refuse_component(component, heads != {head}, "cleanup worktree HEAD changed after planning")
    refuse_component(component, _git(worktree, "status", "--porcelain"), "dirty worktree will not be removed")


def prepare_cleanup(component: dict[str, Any], *, confirm: bool) -> dict[str, Any]:
    if local_integration.is_local(component):
        local_integration.reject_cleanup(component)
    refuse(not confirm, "cleanup requires --confirm-cleanup")
    repo, branch = Path(component["repository"]), component.get("checked_out_branch")
    refuse_component(component, not branch or _protected(branch), "protected or unknown branch cannot be cleaned")
    refuse_component(component, _git(repo, "branch", "--show-current") != branch,
                     "current branch is not the planned cleanup branch")
    head = _git(repo, "rev-parse", "HEAD")
    refuse_component(component, head != (component.get("source_commit") or head),
                     "current HEAD is not the planned cleanup commit")
    common, worktree = _owning_repository(repo), repo.resolve()
    refuse_component(component, common == worktree, _PRIMARY)
    refuse_component(component, _registered(common, repo) != (head, branch),
                     "current worktree identity does not match the planned checkout")
    target = component["target_branch"]
    refuse_component(component, not _in_fetched_target(repo, head, target), f"branch is not merged into origin/{target}")
    refuse_component(component, _remote_tip(common, branch) != head, "remote branch tip changed before cleanup")
    return {"worktree": str(worktree), "task_directory": str(worktree.parent), "common_repo": str(common),
            "branch": branch, "head": head, "remote_head": head, "target": target}


def cleanup_component(component: dict[str, Any], *, confirm: bool, intent: dict[str, Any] | None = None,
                      phase_callback: Any=None) -> dict[str, Any]:
    if local_integration.is_local(component):
        local_integration.reject_cleanup(component)
    refuse(not confirm, "cleanup requires --confirm-cleanup")
    if intent is None:
        intent = prepare_cleanup(component, confirm=confirm)
    worktree, folder, common = (Path(str(intent[key])) for key in ("worktree", "task_directory", "common_repo"))
    branch, approved_tip = str(intent["branch"]), str(intent.get("remote_head", intent["head"]))
    _check_owner(component, common)
    refuse_component(component, _remote_tip(common, branch) not in (None, approved_tip),
                     "refusing cleanup after the remote branch tip changed")
    phases = {}

    def completed(name, value):
        phases[name] = value
        if phase_callback:
            phase_callback(name, value)

    if worktree.exists():
        _check_worktree(component, intent)
        _git(common, "worktree", "remove", str(worktree))
    completed("worktree_removed", {"path": str(worktree)})

    present = _run(common, "show-ref", "--verify", "--quiet", HEADS + branch).returncode
    refuse_component(component, present not in {0, 1, 128}, f"could not inspect local branch {branch}")
    if present == 0:
        _delete_local_branch(component, common, intent)
    # update-ref leaves the upstream configuration behind, also when only it ran before an interruption.
    _git(common, "config", "--remove-section", f"branch.{branch}", check=False)
    completed("local_branch_removed", {"branch": branch})

    tip = _remote_tip(common, branch)
    if tip is not None:
        refuse_component(component, tip != approved_tip, "refusing to delete a remote branch with a changed tip")
        lease = f"--force-with-lease={HEADS}{branch}:{approved_tip}"
        push = _run(common, "push", lease, "origin", f":{HEADS}{branch}", text=True, capture_output=True)
        refuse_component(component, push.returncode, "remote branch deletion failed")
        refuse_component(component, _remote_tip(common, branch) is not None, "remote branch deletion was not verified")
    completed("remote_branch_removed", {"branch": branch})

    place = {"branch": branch, "worktree": str(worktree), "task_directory": str(folder)}
    if folder.exists():
        if remaining := [str(path) for path in folder.iterdir()]:
            completed("task_directory_pending", {"path": str(folder), "remaining": remaining})
            return {"cleaned": False, **place, "task_directory_pending": True, "phases": phases}
        folder.rmdir()
    completed("task_directory_removed", {"path": str(folder)})
    return {"cleaned": True, **place, "phases": phases}


def _cleanup_progress(component, intent):
    fields = [intent.get(key) for key in ("worktree", "task_directory", "common_repo", "branch", "head")]
    refuse(any(not isinstance(value, str) or not value.strip() for value in fields), "cleanup intent is incomplete")
    worktree, folder, common = map(Path, fields[:3])
    branch, head = fields[3:]
    refuse(not all(path.is_absolute() for path in (worktree, folder, common)) or _protected(branch),
           "cleanup intent contains unsafe paths or branch")
    planned = Path(component["repository"]).resolve()
    refuse(worktree.resolve() != planned or folder != planned.parent,
           "cleanup intent no longer matches the frozen repository")
    refuse(not common.is_dir(), "cleanup common repository is unavailable")
    with explained("cleanup common repository cannot be inspected"):
        _check_owner(component, common)
    with explained("cleanup worktree cannot be inspected"):
        _check_worktree(component, intent)
    removed = not worktree.exists()
    local_tip = _git(common, "rev-parse", "--verify", "--quiet", HEADS + branch, check=False)
    refuse(local_tip not in ("", head), "local branch tip changed after cleanup was approved")
    remote_tip = _remote_tip(common, branch)
    refuse(remote_tip not in (None, head), "remote branch tip changed after cleanup was approved")
    present = folder.exists()
    remaining = [str(path) for path in folder.iterdir()] if present else []
    observed = {"worktree_removed": removed, "local_branch_present": bool(local_tip),
                "remote_branch_present": remote_tip is not None, "remote_branch_head": remote_tip,
                "task_directory_present": present, "task_directory_remaining": remaining}
    if removed and not local_tip and remote_tip is None:
        done = {"already_succeeded": True, "safe_to_retry": False}
        if remaining:
            return {**done, "shared_task_directory_pending": True, "observed": observed,
                    "reason": "component cleanup is complete; shared task directory awaits the other repositories"}
        if not present:
            return {**done, "observed": observed}
    return {"safe_to_retry": True, "observed": observed, "reason": "cleanup phases remain and are idempotently retryable"}


def reconcile_cleanup(component: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
    if local_integration.is_local(component):
        local_integration.reject_cleanup(component)
    try:
        return _cleanup_progress(component, intent)
    except ReleaseError as exc:
        return {"safe_to_retry": False, "reason": str(exc)}
