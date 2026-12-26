from copy import deepcopy
import json

from qorqut import file_identity
from qorqut.private_files import read_private_file
from qorqut_agentic.changes import normalize_attribution

from . import layout_git, layout_intent
from .installation import REQUIRED_REFS, SEEDS, _require, _verify_inventory
from .layout_files import without_mode
from .layout_inspection import transform_inventory, transform_legacy, validate_catalog
from .layout_intent import PREFERENCES as _RESOURCE, _conflict, body_of, complete_plan, object_id
from .plans import _validate_manifest, build_import_plan
from .support import HEX, canonical, digest, is_hex, is_instance_id, relative, sealed, without
from .upgrade import MAX_RECORD, _unique, history_directory, history_snapshot
from .view import HostAgenticView

PLAN_KEYS = {"schema_version", "kind", "layout_change", "binding", "export", "selected_extensions", "preservation", "path_map", "ref_map",
             "rewrites", "files", "target_inventory", "identity", "state", "git", "legacy_authored_files", "existing_authored_files",
             "preference_seed", "conflicts", "complete", "plan_digest"}
_SHA, _OID = HEX[64], HEX[40]
_SINGLETON = {"agentic.yaml", "SKILL.md"}


def validate_legacy_provenance(prior):
    for key, folder, required in (("management_seed", "management", SEEDS["agentic-management"][1]),
                                  ("overseer_seed", "overseer", SEEDS["overseer"][1][:2])):
        seed, message = prior.get(key), f"Unsupported legacy {key} provenance"
        _require(isinstance(seed, dict) and set(seed) == {"distribution", "version", "resource", "files"}
                 and seed["distribution"] == "qorqut-agentic" and isinstance(seed["version"], str) and seed["version"].strip()
                 and seed["resource"] == "qorqut_agentic/resources/" + folder and isinstance(seed["files"], dict)
                 and set(required) <= seed["files"].keys() and len(seed["files"]) <= 100000, message)
        for path, sha in seed["files"].items():
            try:
                relative(path)
            except (ValueError, TypeError) as exc:
                raise ValueError(message) from exc
            _require(len(path) <= 4096 and path.count("/") < 64 and is_hex(sha), message)


def _check_prior(prior, prior_sha256, plan):
    selected = prior.get("selected_extensions")
    _require(is_instance_id(prior.get("instance_id")) and isinstance(prior.get("root"), str) and isinstance(prior.get("state"), str)
             and is_hex(prior.get("initial_commit"), 40) and is_hex(prior.get("source_manifest_sha256")) and isinstance(selected, list)
             and all(isinstance(value, str) and value for value in selected) and selected == sorted(set(selected)),
             "Malformed prior binding identity or selection")
    keys, preservation = ("version", "instance_id", "root", "state", "source_manifest_sha256"), plan["preservation"]
    _require(plan["binding"] == {**{key: prior.get(key) for key in keys}, "record_sha256": prior_sha256}
             and plan["selected_extensions"] == selected and prior["inventory_sha256"] == digest(prior["inventory"])
             and preservation["original_import_manifest"] == prior["import_manifest"]
             and preservation["original_seed_provenance"] == {
                 key: prior[key] for key in ("management_seed", "overseer_seed", "preferences_seed") if key in prior},
             "Prior binding does not match reviewed plan")
    _validate_manifest(prior["import_manifest"])
    validate_legacy_provenance(prior)


def _check_git(git, plan, intent):
    _require(git["phase"] == "git_published" and git["plan_digest"] == plan["plan_digest"]
             and git["intent_sha256"] == intent["receipt_sha256"] and git["attribution"] == intent["attribution"]
             and git["parent"] == intent["head"] and git["original_index_sha256"] == intent["index"]["sha256"]
             and is_hex(git["commit"], 40) and is_hex(git["relocation_sha256"]), "Completed Git receipt does not match intent")
    _require(object_id(layout_git.commit_body(git["tree"], git["parent"], git), "commit") == git["commit"]
             and git["identity"] == layout_git._IDENTITY and git["message"] == layout_git._message(plan)
             and file_identity.records_match(without_mode(git["root"]), plan["identity"]["root"]), "Completed Git commit identity mismatch")


def _authored(plan, intent):
    metadata = {**plan["legacy_authored_files"], **plan["existing_authored_files"]}
    authored = {path: body_of(item) for path, item in intent["authored"].items()}
    _require(authored.keys() == metadata.keys(), "Incomplete retained authored evidence")
    for path, item in intent["authored"].items():
        body = authored[relative(path)]
        _require(digest(body) == item["sha256"] and metadata[path] == {"sha256": item["sha256"], "mode": item["mode"], "bytes": len(body)},
                 "Retained authored evidence mismatch")
    return authored


def _exported_preferences(plan, intent, files):
    """``(provenance, files)`` of preferences that the plan takes from the export."""
    seed = plan["preference_seed"]
    _require(intent["schema_version"] == 2, "Missing retained export manifest evidence for verified preferences")
    manifest = body_of(intent["export_manifest"])
    _require(intent["export_manifest"]["sha256"] == digest(manifest), "Retained export manifest checksum mismatch")
    layout_intent._manifest(manifest, plan)
    _require(isinstance(seed, dict) and set(seed) == {"source_manifest_sha256", "resource", "supplier_commit", "supplier_tree", "files"}
             and seed["resource"] == _RESOURCE and isinstance(seed["files"], dict) and _SINGLETON <= seed["files"].keys(),
             "Invalid verified preference provenance")
    seeded = {}
    for path, sha in seed["files"].items():
        target = "user-preferences/" + relative(path)
        _require(is_hex(sha) and target in files and digest(files[target]) == sha, "Verified preference seed bytes mismatch")
        seeded[target] = files[target]
    return {"kind": "layout_verified_export_seed", **deepcopy(seed)}, seeded


def _preserved_preferences(plan, prior_sha256, authored):
    _require(plan["preference_seed"] is None, "Unexpected preference seed")
    old, current = ({path.removeprefix(prefix): digest(body) for path, body in authored.items() if path.startswith(prefix)}
                    for prefix in ("packages/user-preferences/", "user-preferences/"))
    _require(bool(old) != bool(current), "Ambiguous preserved preferences")
    files = old or current
    _require(_SINGLETON <= files.keys(), "Missing preserved preferences singleton")
    _require(all(plan["path_map"].get("packages/user-preferences/" + path) == ["user-preferences/" + path] for path in old),
             "Invalid preserved preferences mapping")
    return {"kind": "preserved_existing", "prior_binding_sha256": prior_sha256, "files": files}, {}


def _check_projection(prior, target, projected):
    required = dict(REQUIRED_REFS)
    kinds = {f"{package['id']}/{entry['id']}": entry["kind"] for package in target["packages"] for entry in package["entries"]}
    for binding in target["bindings"]:
        if binding["enabled"]:
            for ref in binding["entry_refs"]:
                required.setdefault(ref, (kinds[ref], None))
    _require(not validate_catalog(projected, required_refs=required), "Projected catalogue or required native bindings invalid")
    _require(all(asset.get("destination") in projected for asset in target["assets"]
                 if asset.get("enabled") and asset.get("kind") in ("instruction", "skill", "manifest", "metadata")),
             "Missing required projected native asset")
    HostAgenticView(None, target)
    _verify_inventory(target, prior["selected_extensions"], prior["source_manifest_sha256"])


def derive_record(prior, prior_raw, plan, intent, git=None):
    """The migrated binding, from retained evidence alone. Without the Git journal it is only a projection that cannot be activated."""
    _require(json.loads(prior_raw, object_pairs_hook=_unique) == prior, "Prior binding bytes differ from supplied record")
    _require(all(isinstance(receipt, dict) and receipt.get("receipt_sha256") == digest(without(receipt, "receipt_sha256"))
                 for receipt in (intent, *(() if git is None else (git,)))), "Layout receipt checksum mismatch")
    prior_sha256 = digest(prior_raw)
    _require(complete_plan(plan) and set(plan) == PLAN_KEYS and intent["plan"] == plan and intent["prior_binding_sha256"] == prior_sha256,
             "Invalid layout plan or prior binding link")
    normalize_attribution(intent["attribution"], trust="host_installer")
    _check_prior(prior, prior_sha256, plan)
    if git is not None:
        _check_git(git, plan, intent)
    authored = _authored(plan, intent)
    mapping = transform_legacy({path: body for path, body in authored.items() if path.startswith("packages/")})
    target, errors = transform_inventory(prior["inventory"], mapping)
    _require(not mapping["conflicts"] and not errors and target == plan["target_inventory"]
             and all(mapping[key] == plan[key] for key in ("path_map", "ref_map", "rewrites")),
             "Layout mapping or target inventory differs from prior")
    files = {path: body_of(item) for path, item in plan["files"].items()}
    _require(all(set(item) == {"sha256", "content_base64"} and item["sha256"] == digest(files[path]) for path, item in plan["files"].items()),
             "Target file bytes mismatch")
    origin = plan["preservation"]["preference_origin"]
    _require(origin in ("verified_export_seed", "preserved_existing"), "Unknown preference origin")
    preferences, seeded = (_exported_preferences(plan, intent, files) if origin == "verified_export_seed"
                           else _preserved_preferences(plan, prior_sha256, authored))
    _require(files == {**mapping["files"], **seeded}, "Target bytes differ from reviewed transformation")
    _check_projection(prior, target, {**{path: body for path, body in authored.items() if not path.startswith("packages/")}, **files})
    record = {key: prior[key] for key in ("instance_id", "root", "state", "source_manifest_sha256", "selected_extensions", "initial_commit",
                                          "management_seed", "overseer_seed")}
    record.update(version=2, inventory=target, inventory_sha256=digest(target), preferences_seed=preferences, import_manifest=sealed({
        "schema_version": 1, "source_digest": target["source_digest"], "plan_digest": plan["plan_digest"],
        "previous_import_digest": prior["import_manifest"]["manifest_digest"],
        "existing_digest": digest({path: item["sha256"] for path, item in intent["authored"].items()}),
        "files": build_import_plan(target)["desired_files"], "bindings": target["bindings"]}, "manifest_digest"))
    if git is not None:
        record["layout_upgrade"] = {
            "format_version": 1, "plan_digest": plan["plan_digest"], "prior_binding_sha256": prior_sha256,
            "intent_sha256": intent["receipt_sha256"], "git_receipt_sha256": git["receipt_sha256"], "resulting_commit": git["commit"],
            "preference_origin": origin}
    return deepcopy(record)


def project(prior_raw, plan, intent):
    """Refuse a plan whose result could not be a valid binding."""
    try:
        derive_record(json.loads(prior_raw, object_pairs_hook=_unique), prior_raw, plan, intent)
    except (ValueError, KeyError, TypeError) as exc:
        raise _conflict(f"Unsupported projected binding: {exc}") from exc


def build_candidate(paths, plan):
    """``(record, its exact bytes, their SHA-256)`` from the retained intent, prior binding and Git journal."""
    sha = plan.get("plan_digest") if isinstance(plan, dict) else None
    _require(is_hex(sha), "Invalid layout plan digest")
    directory = history_directory(paths)
    layout_intent._safe_ancestors(directory)
    intent = layout_intent._read_intent(directory / f"layout-{sha}.json")
    prior_raw = read_private_file(history_snapshot(paths, intent["prior_binding_sha256"]), max_bytes=MAX_RECORD)
    prior = json.loads(prior_raw, object_pairs_hook=_unique)
    git = layout_git._read_journal(directory / f"git-layout-{sha}.json")
    _require((prior.get("root"), prior.get("state")) == (str(paths.agentic_root), str(paths.agentic_runtime)),
             "Prior binding paths differ from instance")
    record = derive_record(prior, prior_raw, plan, intent, git)
    raw = canonical(record) + b"\n"
    _require(len(raw) <= MAX_RECORD, "Candidate binding exceeds size bound")
    return record, raw, digest(raw)
