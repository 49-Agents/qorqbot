from copy import deepcopy
import json

from qorqut.private_files import read_private_file

from .plans import _validate_manifest
from .support import digest
from .upgrade import MAX_RECORD, _unique, history_directory, history_snapshot
from .view import HostAgenticView

_PROOF = ("plan_digest", "intent_sha256", "prior_binding_sha256")


def comparison_baseline(paths, record):
    """The supplier digests of files that the layout upgrade rewrote, with the proof they come from.

    The caller has already validated the installed binding and its layout evidence."""
    metadata = record.get("layout_upgrade")
    if metadata is None:
        return {"layout_proof": None, "files": {}}
    from .layout_intent import _read_intent

    intent = _read_intent(history_directory(paths) / f"layout-{metadata['plan_digest']}.json")
    prior_sha256 = metadata["prior_binding_sha256"]
    raw = read_private_file(history_snapshot(paths, prior_sha256), max_bytes=MAX_RECORD)
    if (digest(raw), intent["receipt_sha256"], intent["prior_binding_sha256"]) != (prior_sha256, metadata["intent_sha256"], prior_sha256):
        raise ValueError("Layout comparison proof differs from binding")
    prior = json.loads(raw, object_pairs_hook=_unique)
    supplier = dict(_validate_manifest(prior["import_manifest"]))
    for key, package in (("management_seed", "agentic-management"), ("overseer_seed", "overseer")):
        for name, sha in prior[key]["files"].items():
            path = f"packages/{package}/{name}"
            if supplier.setdefault(path, sha) != sha:
                raise ValueError("Ambiguous legacy supplier baseline: " + path)
    plan, files, origins = intent["plan"], {}, {}
    for old, targets in plan["path_map"].items():
        if not isinstance(targets, list) or len(targets) != len(set(targets)):
            raise ValueError("Ambiguous layout comparison mapping: " + old)
        captured = plan["legacy_authored_files"].get(old)
        supplied = old in supplier and captured is not None and captured["sha256"] == supplier[old]
        for target in targets:
            if origins.setdefault(target, old) != old:
                raise ValueError("Conflicting layout comparison targets: " + target)
        for target in targets if supplied else ():
            item = plan["files"].get(target)
            if not isinstance(item, dict) or "sha256" not in item:
                raise ValueError("Missing layout comparison target: " + target)
            files[target] = item["sha256"]
    return {"layout_proof": {key: metadata[key] for key in _PROOF}, "files": files}


def _custom(source_id):
    return source_id.startswith("custom-") or source_id == "email-guidance"


def _add_rows(rows, retained, key, conflict):
    """Append each retained row that ``rows`` lacks; ``conflict(identity)`` names one with other contents."""
    known = {key(row): row for row in rows}
    for row in retained:
        identity = key(row)
        if identity not in known:
            known[identity] = deepcopy(row)
            rows.append(known[identity])
        elif known[identity] != row:
            raise ValueError(conflict(identity))


def _add_package(packages, old, custom):
    chosen = {path: item for path, item in old["files"].items() if item["provenance"]["source_id"] in custom}
    if not chosen:
        return
    name = old["id"]
    package = next((row for row in packages if row["id"] == name), None)
    if package is None:
        if len(chosen) != len(old["files"]):
            raise ValueError("Ambiguous mixed-source custom package: " + name)
        packages.append(deepcopy(old))
        return
    if any(old.get(key) != package.get(key) for key in (old.keys() | package.keys()) - {"files", "entries"}):
        raise ValueError("Conflicting custom package: " + name)
    for path, item in chosen.items():
        if package["files"].setdefault(path, deepcopy(item)) != item:
            raise ValueError(f"Conflicting custom package path: {name}/{path}")
    _add_rows(package["entries"], [entry for entry in old["entries"] if entry["path"] in chosen], lambda entry: entry["id"],
              lambda entry_id: f"Conflicting custom entry: {name}/{entry_id}")
    package["entries"].sort(key=lambda entry: entry["id"])
    package["files"] = dict(sorted(package["files"].items()))


def target_inventory(prior, standard, selected, manifest_sha, *, required_roles=None):
    """The standard inventory with the installed custom sources that the export does not supply.

    ``required_roles`` None holds a replayed update to the stored set, which its sources were made for."""
    from .installation import STORED_REQUIRED_ROLES, _verify_inventory

    HostAgenticView(None, prior)
    result, installed = deepcopy(standard), {source["id"] for source in prior["sources"]}
    if any(_custom(source["id"]) and source["id"] not in installed for source in result["sources"]):
        raise ValueError("New explicit custom source requires separate registration")
    custom = set(filter(_custom, installed))
    _add_rows(result["sources"], [source for source in prior["sources"] if source["id"] in custom], lambda source: source["id"],
              lambda source_id: "Conflicting explicit custom source: " + source_id)
    for old in prior["packages"]:
        _add_package(result["packages"], old, custom)
    for field, key in (("assets", lambda row: row["destination"]), ("bindings", lambda row: (row["kind"], row["native_id"]))):
        _add_rows(result[field], [row for row in prior[field] if row["source_id"] in custom], key,
                  lambda identity: f"Conflicting custom {field}: {identity}")
    result["sources"].sort(key=lambda source: source["id"])
    result["source_digest"] = digest(result["sources"])
    result["coverage"].update(asset_count=len(result["assets"]), package_count=len(result["packages"]))
    _verify_inventory(result, selected, manifest_sha, required_roles=required_roles or STORED_REQUIRED_ROLES)
    HostAgenticView(None, result)
    return result
