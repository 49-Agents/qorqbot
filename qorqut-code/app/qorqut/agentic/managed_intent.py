from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from qorqut import file_identity
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.store import Store, _verify_layout
from qorqut_agentic.util import iso, new_id

from . import installation, layout_runtime, managed_plan, managed_runtime_evidence, managed_sources, managed_witness
from .installation import IDENTITY, prepare_installation
from .layout_inspection import inspect_git, inspect_runtime, read_legacy_tree
from .layout_intent import MAX_CAPTURE_BYTES, MAX_INTENT_BYTES, _capture_manifest, _conflict, _read_index, body_of, item_of as _item
from .provisioning import plan as provision_plan
from .support import canonical, crosses_link, digest, encoded, is_count, is_hex, relative, sealed, without
from .upgrade import MAX_RECORD, _unique, read_binding_bytes

_KEYS = {"schema_version", "kind", "phase", "plan", "attribution", "prior_binding_sha256", "export_manifest", "standard_inventory",
         "source_witnesses", "seeds", "authored", "absent", "index", "head", "runtime_before", "fixed", "receipt_sha256"}
_PLAN_KEYS = {"schema_version", "kind", "binding", "history", "export", "selected_extensions", "target_inventory", "import",
              "management_seed", "overseer_seed", "preferences_seed", "changes", "preservation", "identity", "git", "state",
              "provisioning", "acknowledge_grants", "conflicts", "complete", "no_change", "plan_digest", "evidence",
              "comparison_baseline"}
_TABLES = {"meta", "inventory", "changes", "change_files", "sqlite_sequence"}
_FAILURES = (ValueError, KeyError, TypeError, OSError)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _decode(item):
    _require(isinstance(item, dict) and set(item) == {"sha256", "content_base64"}, "Invalid retained bytes")
    raw = body_of(item)
    _require(digest(raw) == item["sha256"] and encoded(raw) == item["content_base64"], "Retained bytes differ from digest")
    return raw


def _retained_plan(plan):
    return deepcopy(without(plan, "_prepared", "grants"))


def _retired_of(plan):
    return plan["extension_retire"]["removed"] if "extension_retire" in plan else None


def _message(plan):
    return f"Agentic managed update\n\nAgentic-managed-plan: {plan['plan_digest']}\n"


def _scan(paths):
    """``(files, metadata)`` of the authored areas."""
    files, metadata = {}, {}
    for area in managed_plan._AREAS:
        if os.path.lexists(paths.agentic_root / area):
            found, issues = read_legacy_tree(paths.agentic_root, area, metadata=metadata)
            _require(not issues, "Unsafe authored capture")
            files.update(found)
    _require(sum(map(len, files.values())) <= MAX_CAPTURE_BYTES, "Authored capture exceeds limit")
    return files, metadata


def _capture_authored(files, metadata):
    return {path: {**_item(body), "mode": metadata[path]["mode"], "bytes": len(body)} for path, body in sorted(files.items())}


def _witness_size(witnesses):
    """The decoded bytes of the used files and the canonical bytes of everything else in the witnesses."""
    return sum(sum(len(_decode(item)) for item in value.values()) if key == "used_files" else len(canonical(value))
               for witness in witnesses.values() for key, value in witness.items())


def _raw_size(files, index, seeds, witnesses):
    """The bytes that count against the capture bound."""
    contents = [*files.values(), index, *(body for seed in seeds.values() for body in seed.values())]
    return sum(map(len, contents)) + _witness_size(witnesses)


def _absent(plan, files):
    """The paths that the plan speaks of and that have no file."""
    known = {*plan["import"]["previous_manifest"]["files"], *plan["import"]["desired_files"]}
    for key, (folder, _) in managed_plan.SEED_FOLDERS.items():
        known.update(f"{folder}/{path}" for block in ("previous_provenance", "desired") for path in plan[key][block]["files"])
    known.update(row["path"] for row in (*plan["changes"], *plan["preservation"]["local_edits"]))
    return sorted(known - files.keys())


def _runtime(paths, changes, fixed):
    with layout_runtime._offline_reader(Store(paths.agentic_runtime)) as conn:
        conn.execute("BEGIN")
        _verify_layout(conn, "3")
        return managed_runtime_evidence.snapshot(conn, [change["path"] for change in changes], fixed and fixed["change_id"])


def capture(paths, plan, *, attribution):
    """The intent of a reviewed plan, in memory only; None for a plan that changes nothing."""
    managed_plan.validate_plan(paths, plan)
    attribution = normalize_attribution(attribution, trust="host_installer")
    wanted = _retained_plan(plan)
    if not wanted.get("complete") or wanted.get("conflicts"):
        raise _conflict("Managed plan has unresolved conflicts")
    try:
        with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True) as record:
            return _capture(paths, wanted, attribution, record)
    except _FAILURES as exc:
        raise _conflict(f"Cannot capture managed intent: {exc}") from exc


def _capture(paths, plan, attribution, record):
    raw, export_root, changes = read_binding_bytes(paths), plan["export"]["root"], plan["changes"]
    _require(digest(raw) == plan["binding"]["record_sha256"], "Prior binding changed")

    def unchanged(message):
        prepared = prepare_installation(export_root, plan["selected_extensions"], _historical=True)
        current = managed_plan._prepare_locked(paths, record, digest(raw), prepared, plan["acknowledge_grants"], _retired_of(plan))
        _require(_retained_plan(current) == plan, message)
        return prepared

    def finish(message):
        unchanged(message)
        _require(read_binding_bytes(paths) == raw, message)

    prepared = unchanged("Managed plan changed since preparation")
    if plan["no_change"]:
        finish("Managed inputs changed during no-op capture")
        return None
    manifest = _capture_manifest(plan)
    components = json.loads(_decode(manifest), object_pairs_hook=_unique)
    seeds = {key: prepared[name] for key, (_, name) in managed_plan.SEED_FOLDERS.items()}
    witnesses = managed_witness.capture(export_root, components, prepared["inventory"], seeds)
    files, metadata = _scan(paths)
    index = _read_index(paths.agentic_root, plan["git"]["index_sha256"])
    _require(_raw_size(files, index, seeds, witnesses) <= MAX_CAPTURE_BYTES, "Managed capture exceeds raw size bound")
    fixed = None
    if changes:
        now = datetime.now(timezone.utc)
        fixed = {"change_id": new_id("chg"), "created_at": iso(now), "identity": dict(IDENTITY), "timestamp": int(now.timestamp()),
                 "message": _message(plan)}
    intent = sealed({
        "schema_version": 1, "kind": "agentic_managed_intent_v1", "phase": "prepared", "plan": plan, "attribution": attribution,
        "prior_binding_sha256": digest(raw), "export_manifest": manifest, "standard_inventory": deepcopy(prepared["inventory"]),
        "source_witnesses": witnesses, "authored": _capture_authored(files, metadata), "absent": _absent(plan, files),
        "seeds": {key: {path: _item(body) for path, body in sorted(seed.items())} for key, seed in seeds.items()},
        "index": _item(index), "head": plan["git"]["head"], "runtime_before": _runtime(paths, changes, fixed), "fixed": fixed}, "receipt_sha256")
    _require(len(canonical(intent)) < MAX_INTENT_BYTES, "Managed intent exceeds encoded size bound")
    _validate(paths, intent, raw, record)
    changed = "Managed inputs changed during capture"
    unchanged(changed)
    managed_witness.recheck(export_root, components, witnesses)
    _require(read_binding_bytes(paths) == raw, changed)
    return intent


def _check_plan(paths, intent, prior_raw, prior):
    plan, sha = intent["plan"], digest(prior_raw)
    _require(isinstance(plan, dict) and set(plan) - _PLAN_KEYS in (set(), {"extension_install"}, {"extension_retire"})
             and _PLAN_KEYS <= set(plan), "Invalid retained plan")
    managed_plan.validate_plan(paths, plan)
    export = plan["export"]
    _require(isinstance(export, dict) and set(export) == {"root", "source_manifest_sha256"} and isinstance(export["root"], str)
             and "\0" not in export["root"] and Path(export["root"]).is_absolute() and ".." not in Path(export["root"]).parts,
             "Invalid retained export path")
    blocks, attribution = managed_plan.binding_blocks(paths, prior, sha), intent["attribution"]
    _require(plan["complete"] is True and plan["conflicts"] == [] and plan["no_change"] is False
             and type(plan["acknowledge_grants"]) is bool and all(plan[key] == block for key, block in blocks.items())
             and intent["prior_binding_sha256"] == sha and isinstance(attribution, dict)
             and attribution == normalize_attribution(without(attribution, "trust"), trust="host_installer")
             and intent["head"] == plan["git"]["head"] and digest(_decode(intent["index"])) == plan["git"]["index_sha256"],
             "Managed intent identity mismatch")
    before, after = prior["selected_extensions"], plan["selected_extensions"]
    old, new = set(before), set(after)
    if before == after:
        _require(set(plan) == _PLAN_KEYS, "Unchanged selection cannot claim an extension change")
    elif old < new:
        _require("extension_retire" not in plan and plan.get("extension_install") == {"before": before, "added": sorted(new - old)},
                 "Managed extension install is not an exact additive selection")
    elif new < old:
        _require("extension_install" not in plan and plan.get("extension_retire") == {"before": before, "removed": sorted(old - new)},
                 "Managed extension retirement is not an exact removal")
    else:
        raise ValueError("Managed extension selection is neither an exact install nor an exact retirement")


def _check_authored(intent, plan):
    """``(files, metadata, runtime inventory rows)`` of the captured authored files."""
    files, metadata, observed = {}, {}, {}
    _require(isinstance(intent["authored"], dict), "Invalid authored evidence")
    for path, item in sorted(intent["authored"].items()):
        _require(relative(path).split("/", 1)[0] in managed_plan._AREAS and isinstance(item, dict)
                 and set(item) == {"sha256", "content_base64", "mode", "bytes"}, "Invalid authored path")
        body = files[path] = _decode(without(item, "mode", "bytes"))
        _require(is_count(item["mode"]) and item["mode"] <= 0o7777 and item["bytes"] == len(body), "Invalid authored metadata")
        observed[path] = {"sha256": item["sha256"], "bytes": len(body)}
        metadata[path] = {**observed[path], "mode": item["mode"]}
    return files, metadata, observed


def _check_fixed(fixed, plan):
    if not plan["changes"]:
        _require(fixed is None, "Unexpected fixed metadata for binding-only update")
        return
    _require(isinstance(fixed, dict) and set(fixed) == {"change_id", "created_at", "identity", "timestamp", "message"}
             and isinstance(fixed["change_id"], str) and fixed["change_id"].startswith("chg_") and is_hex(fixed["change_id"][4:], 32)
             and isinstance(fixed["created_at"], str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", fixed["created_at"])
             and fixed["identity"] == IDENTITY and is_count(fixed["timestamp"]) and fixed["message"] == _message(plan),
             "Invalid fixed managed event identity")
    _require(int(datetime.fromisoformat(fixed["created_at"].replace("Z", "+00:00")).timestamp()) == fixed["timestamp"],
             "Managed event and commit timestamps differ")


def _check_runtime(runtime, plan, observed):
    _require(isinstance(runtime, dict) and set(runtime) == {"schema_sha256", "tables", "protected", "changed_inventory_before",
                                                            "changes_sequence_before", "feed_head", "inspection"}
             and is_hex(runtime["schema_sha256"]) and isinstance(runtime["tables"], dict) and isinstance(runtime["protected"], dict)
             and runtime["tables"].keys() == runtime["protected"].keys() and _TABLES <= runtime["tables"].keys()
             and runtime["feed_head"] == plan["state"]["feed_sequence"], "Invalid managed runtime evidence")
    rows, size = managed_runtime_evidence.MAX_ROWS, managed_runtime_evidence.MAX_BYTES
    for name, whole in runtime["tables"].items():
        rest = runtime["protected"][name]
        for value in (whole, rest):
            _require(isinstance(value, dict) and set(value) == {"rows", "sha256"} and is_count(value["rows"]) and value["rows"] <= rows
                     and is_hex(value["sha256"]), "Invalid runtime table fingerprint")
        _require(rest["rows"] <= whole["rows"], "Invalid runtime protected count")
    _require(runtime["changed_inventory_before"] == {change["path"]: observed.get(change["path"]) for change in plan["changes"]},
             "Managed prior inventory evidence differs")
    sequence, inspection = runtime["changes_sequence_before"], runtime["inspection"]
    _require((sequence is None or is_count(sequence)) and isinstance(inspection, dict)
             and set(inspection) == {"rows", "bytes", "row_limit", "byte_limit"}, "Invalid runtime inspection bounds")
    _require((inspection["row_limit"], inspection["byte_limit"]) == (rows, size) and is_count(inspection["rows"])
             and is_count(inspection["bytes"]) and inspection["bytes"] <= size
             and inspection["rows"] == sum(value["rows"] for value in runtime["tables"].values()) <= rows, "Invalid runtime inspection totals")


def _validate(paths, intent, prior_raw, prior):
    """Derive the inventory, the plan's decisions and the event again from the retained bytes and require the recorded ones."""
    _require(isinstance(intent, dict) and set(intent) == _KEYS and type(intent["schema_version"]) is int and intent["schema_version"] == 1
             and intent["kind"] == "agentic_managed_intent_v1" and intent["phase"] == "prepared"
             and intent["receipt_sha256"] == digest(without(intent, "receipt_sha256")), "Invalid managed intent envelope")
    _check_plan(paths, intent, prior_raw, prior)
    plan, standard, witnesses = intent["plan"], intent["standard_inventory"], intent["source_witnesses"]
    selected, manifest, manifest_sha = plan["selected_extensions"], _decode(intent["export_manifest"]), plan["export"]["source_manifest_sha256"]
    _require(digest(manifest) == manifest_sha, "Retained export manifest mismatch")
    _require(isinstance(intent["seeds"], dict) and intent["seeds"].keys() == managed_plan.SEED_FOLDERS.keys(), "Invalid retained seeds")
    seeds = {key: {path: _decode(item) for path, item in seed.items()} for key, seed in intent["seeds"].items()}
    managed_witness.validate(plan["export"]["root"], manifest, standard, seeds, witnesses, selected)
    target = managed_sources.target_inventory(prior["inventory"], standard, selected, manifest_sha)
    _require(target == plan["target_inventory"], "Managed target inventory differs")
    comparison = managed_sources.comparison_baseline(paths, prior)
    _require(comparison == plan["comparison_baseline"], "Managed comparison proof differs")
    files, metadata, observed = _check_authored(intent, plan)
    _require(_raw_size(files, _decode(intent["index"]), seeds, witnesses) <= MAX_CAPTURE_BYTES and intent["absent"] == _absent(plan, files),
             "Invalid authored capture bounds or absent paths")
    _require(digest(observed) == plan["state"]["inventory_sha256"] == plan["state"]["authored_inventory_sha256"],
             "Retained authored files differ from runtime inventory")
    prepared = {"inventory": standard, "source_manifest_sha256": manifest_sha, "selected_extensions": selected,
                **{name: seeds[key] for key, (_, name) in managed_plan.SEED_FOLDERS.items()}}
    _, imported, blocks, changes, preserved, conflicts = managed_plan._content_plan(prior, prepared, target, comparison, files, metadata)
    derived = {"import": imported, "changes": changes, "preservation": managed_plan.preservation(metadata, changes, preserved),
               "preferences_seed": prior["preferences_seed"], **blocks}
    _require(not conflicts and all(plan[key] == value for key, value in derived.items()),
             "Managed supplier decisions differ from retained evidence")
    _check_fixed(intent["fixed"], plan)
    _check_runtime(intent["runtime_before"], plan, observed)
    return intent


def _check_identity(paths, saved):
    folders = {"root": paths.agentic_root, "state": paths.agentic_runtime}
    present = {}
    for name, path in folders.items():
        _require(path.is_absolute() and not crosses_link(path), "Unsafe managed instance identity")
        info = path.stat(follow_symlinks=False)
        present[name] = {"device": info.st_dev, "inode": info.st_ino}
    return (isinstance(saved, dict) and saved.keys() == folders.keys()
            and all(file_identity.matches(saved[name], present[name], file_identity.parent_volume(path)) for name, path in folders.items()))


def validate(paths, intent, prior_raw):
    """``_validate`` for an intent that is not applied yet: the installed binding and all present state must still be the captured ones."""
    if len(prior_raw) > MAX_RECORD or len(canonical(intent)) >= MAX_INTENT_BYTES:
        raise _conflict("Managed intent exceeds size bound")
    try:
        prior = json.loads(prior_raw, object_pairs_hook=_unique)
        with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True) as record:
            _require(record == prior and read_binding_bytes(paths) == prior_raw, "Prior binding is not the installed binding")
            _validate(paths, intent, prior_raw, prior)
            plan = intent["plan"]
            _require(inspect_git(paths.agentic_root, entire_worktree=True) == plan["git"], "Git changed since intent capture")
            files, metadata = _scan(paths)
            _require(_capture_authored(files, metadata) == intent["authored"], "Authored files changed since intent capture")
            _require(_check_identity(paths, plan["identity"]) and provision_plan(paths) == plan["provisioning"],
                     "Managed instance identity or provisioning changed")
            state = inspect_runtime(paths.agentic_runtime, paths.agentic_root, prior["instance_id"])
            managed_plan._state_evidence(paths, state, files)
            _require(state == plan["state"], "Runtime changed since intent capture")
            _require(_runtime(paths, plan["changes"], intent["fixed"]) == intent["runtime_before"], "Runtime logical evidence differs")
            return intent
    except _FAILURES as exc:
        raise _conflict(f"Invalid managed intent: {exc}") from exc


def _parse(raw):
    intent = json.loads(raw, object_pairs_hook=_unique)
    _require(canonical(intent) + b"\n" == raw, "Noncanonical managed intent")
    return intent


def _read_retained(paths, raw, prior_raw):
    """The intent of these bytes; the caller proves the prior binding's ancestry and the update's phase."""
    if not isinstance(raw, bytes) or len(raw) > MAX_INTENT_BYTES or len(prior_raw) > MAX_RECORD:
        raise _conflict("Invalid retained managed evidence size")
    try:
        return _validate(paths, _parse(raw), prior_raw, json.loads(prior_raw, object_pairs_hook=_unique))
    except _FAILURES as exc:
        raise _conflict(f"Invalid retained managed intent: {exc}") from exc
