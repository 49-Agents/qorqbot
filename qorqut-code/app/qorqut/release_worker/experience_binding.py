"""Trusted, plan-bound persistent channel datasets. No executable plugin hooks."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from qorqut_system import locks, private_files

from .errors import ReleaseError, refuse
from .io import atomic_json, digest, durable_makedirs, fsync_directory

_PATHS = ("data_root", "dataset_path", "source_view", "receipt_path")
_FIELDS = {"schema_version", "channel_id", "dataset_id", "contract_sha256", *_PATHS}


def validate_selection(selection, component, installation):
    refuse(not isinstance(selection, dict) or set(selection) != _FIELDS or selection["schema_version"] != 1,
           "experience_binding requires the fixed schema 1 selection")
    refuse(component["category"] != "plugin" or selection["channel_id"] != component["id"],
           "experience binding must target its owning channel plugin")
    try:
        uuid.UUID(selection["dataset_id"])
    except (ValueError, TypeError):
        raise ReleaseError("dataset_id must be a stable UUID") from None
    for field in _PATHS:
        path = Path(selection[field]) if isinstance(selection[field], str) else Path()
        refuse(not path.is_absolute() or ".." in path.parts, f"experience_binding.{field} must be an absolute safe path")
        refuse({"worktrees", ".worktrees", ".git"} & set(path.parts), "live experience paths cannot be worktrees or Git data")
    root, dataset, source, receipt = (Path(selection[field]) for field in _PATHS)
    refuse(dataset != root / "plugin-experiences" / component["id"] / "sessions",
           "dataset_path must agree with the fixed persistent layout")
    refuse(source.is_relative_to(root) or root.is_relative_to(source),
           "data root must be outside the installed source view")
    refuse(receipt != source / "experiences/binding.json", "binding receipt must belong to the installed source view")
    owners = installation, component.get("adoption_recipe", {})
    forbidden = [owner[key] for owner in owners for key in ("release_root", "projects_root") if owner.get(key)]
    for path in (root, source):
        refuse({"artifacts", "skills"} & set(path.parts), "binding/data cannot be in immutable artifacts or skill subtrees")
        refuse(any(path.is_relative_to(folder) for folder in forbidden), "binding/data cannot be in releases or projects")
    sha = selection["contract_sha256"]
    refuse(not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha), "contract_sha256 must bind exact sidecar bytes")


def contract_format(contract, channel, problem):
    """2 or 3; any other contract than the supported one is refused with the problem."""
    session_format = contract.get("session_format") if isinstance(contract, dict) else None
    refuse(type(session_format) is not int or session_format not in (2, 3) or contract != {
        "schema_version": 1, "channel_id": channel, "session_format": session_format,
        "binding": "experiences/sessions", "dataset_layout": f"plugin-experiences/{channel}/sessions"}, problem)
    return session_format


def dataset_marker(selection, session_format):
    return {"schema_version": 1, "dataset_id": selection["dataset_id"], "channel_id": selection["channel_id"],
            "session_format": session_format}


def _installed_format(folder, selection):
    path = Path(folder, "experiences/contract.json")
    refuse(path.is_symlink() or not path.is_file(), "experience contract is missing/nonregular")
    raw = path.read_bytes()
    try:
        contract = json.loads(raw)
    except ValueError:
        raise ReleaseError("invalid experience contract JSON") from None
    session_format = contract_format(contract, selection["channel_id"], "unsupported experience sidecar contract")
    refuse(hashlib.sha256(raw).hexdigest() != selection["contract_sha256"], "experience contract differs from frozen plan")
    return session_format


def _no_alias(path):
    refuse(path.resolve() != path, f"owned path aliases a symlink: {path}")
    refuse(any(part.is_symlink() for part in (path, *path.parents)), f"owned path has a symlink ancestor: {path}")
    return path


def _links_to(binding, dataset):
    return binding.is_symlink() and private_files.read_link(binding) == str(dataset)


@contextmanager
def _dataset_lock(root):
    durable_makedirs(_no_alias(root))
    with (root / ".experience-bindings.lock").open("a+b") as stream:
        locks.acquire(stream)  # until the stream is closed
        yield


def expected_receipt(plan, component):
    selection = component["experience_binding"]
    copied = ("dataset_id", "dataset_path", "source_view", "contract_sha256")
    return {"schema_version": 1, "operation": "bind-experiences", "outcome": "verified",
            "release_id": plan["release_id"], "plan_digest": plan["plan_digest"], "component": component["id"],
            "source_commit": component["source_commit"], "channel_id": component["id"],
            "selection_digest": digest(selection), **{key: selection[key] for key in copied},
            "binding_path": str(Path(selection["source_view"], "experiences/sessions"))}


def _verify_dataset(selection, session_format):
    dataset = Path(selection["dataset_path"])
    marker = _no_alias(dataset.parent) / "dataset.json"
    _no_alias(dataset)
    refuse(not marker.is_file() or marker.is_symlink() or not dataset.is_dir()
           or json.loads(marker.read_text()) != dataset_marker(selection, session_format),
           "persistent dataset identity is missing/mismatched; reconcile without deleting data")


def verify_binding(plan, component):
    selection = component["experience_binding"]
    validate_selection(selection, component, plan["installation"])
    _verify_dataset(selection, _installed_format(_no_alias(Path(selection["source_view"])), selection))
    expected = expected_receipt(plan, component)
    binding, dataset = Path(expected["binding_path"]), selection["dataset_path"]
    refuse(not _links_to(binding, dataset) or str(binding.resolve()) != dataset, "experience binding is absent or incorrect")
    receipt = _no_alias(Path(selection["receipt_path"]))
    refuse(not receipt.is_file() or json.loads(receipt.read_text()) != expected,
           "experience binding receipt does not match the frozen plan")
    return expected


def bind_experiences(plan, component, artifact):
    selection = component["experience_binding"]
    validate_selection(selection, component, plan["installation"])
    _installed_format(artifact, selection)
    source, dataset, root = (Path(selection[key]) for key in ("source_view", "dataset_path", "data_root"))
    session_format = _installed_format(_no_alias(source), selection)
    binding = _no_alias(source / "experiences") / "sessions"

    def bound(outcome):
        present = os.path.lexists(binding)
        refuse(present and not _links_to(binding, dataset),
               f"existing binding path requires reconciliation; nothing is {outcome}")
        return present

    bound("changed")
    with _dataset_lock(root):
        parent = _no_alias(dataset.parent)
        _no_alias(dataset)
        marker = parent / "dataset.json"
        if not marker.exists():
            refuse(parent.exists() and any(parent.iterdir()), "nonempty unowned dataset path requires reconciliation")
            durable_makedirs(parent, anchor=root)
            atomic_json(marker, dataset_marker(selection, session_format))
        refuse(json.loads(marker.read_text()) != dataset_marker(selection, session_format),
               "persistent dataset marker differs; reconcile without changing it")
        durable_makedirs(dataset, anchor=root)
        _verify_dataset(selection, session_format)
        if not bound("deleted"):
            private_files.make_link(dataset, binding, target_is_directory=True)
        fsync_directory(binding.parent)  # an earlier attempt may have left its link unflushed
        atomic_json(Path(selection["receipt_path"]), expected_receipt(plan, component))
        return verify_binding(plan, component)


def unbind_experiences(plan, component):
    """Only for an approved recovery; the dataset stays."""
    selection = component["experience_binding"]
    receipt = verify_binding(plan, component)
    with _dataset_lock(Path(selection["data_root"])):
        binding = Path(receipt["binding_path"])
        binding.unlink()
        fsync_directory(binding.parent)
        result = {**receipt, "operation": "unbind-experiences", "dataset_retained": True}
        atomic_json(Path(selection["receipt_path"]), result)
        return result


def main(argv=None):
    from .manifest import load_plan
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--component", required=True)
    parser.add_argument("--artifact", required=True, type=Path)
    parser.add_argument("--operation", choices=("bind", "verify", "unbind"), default="verify")
    args = parser.parse_args(argv)
    plan = load_plan(args.plan)
    component = next(item for item in plan["components"] if item["id"] == args.component)
    scope = {"bind": "adopt", "unbind": "recover"}.get(args.operation)
    if scope:
        approvals = json.loads(args.plan.with_name("record.json").read_text()).get("approvals", {})
        refuse(approvals.get(scope, {}).get("plan_digest") != plan["plan_digest"],
               "binding mutation needs the exact plan authorization")
    if args.operation == "bind":
        receipt = bind_experiences(plan, component, args.artifact)
    else:
        receipt = (unbind_experiences if scope else verify_binding)(plan, component)
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
