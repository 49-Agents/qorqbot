from collections.abc import Mapping
from copy import deepcopy

import yaml

from .inventory import is_preferences, package_path
from .support import ImportFailure, decoded, digest, encoded, identifier, is_hex, relative, sealed, without


def _files(value):
    if not isinstance(value, Mapping):
        raise ImportFailure("invalid_files", "existing_files must be a path-to-bytes mapping")
    result = {}
    for path, body in value.items():
        relative(path)
        if isinstance(body, str):
            body = body.encode()
        elif isinstance(body, dict) and set(body) == {"content_base64"}:
            body = decoded(body["content_base64"])
        if not isinstance(body, bytes):
            raise ImportFailure("invalid_files", "File values must be bytes, text or {content_base64}", path=path)
        result[path] = body
    return result


def _validate_manifest(manifest):
    def invalid(message, **details):
        return ImportFailure("invalid_previous_import", message, **details)

    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or not isinstance(manifest.get("files"), dict):
        raise invalid("Expected an import manifest returned by apply_import_plan")
    if manifest.get("manifest_digest") != digest(without(manifest, "manifest_digest")):
        raise invalid("Previous import manifest digest does not match")
    for path, sha in manifest["files"].items():
        relative(path)
        if not is_hex(sha):
            raise invalid("Invalid file digest", path=path)
    return manifest["files"]


def _importable(package_id, path):
    return (path.startswith("native/")
            or package_id == "runtime-instructions" and (path in {"index.json", "README.md"}
                                                         or path.startswith("messages/") and path.endswith(".md"))
            or package_id == "tool-instructions" and path in {"index.json", "README.md", "messages.json"}
            or package_id == "user-preferences" and path == "SKILL.md"
            or package_id == "imported-email-management" and path.startswith("guidance/email/"))


def _desired(inventory):
    """The bytes of every file the inventory's import writes, by path below the authoring root."""
    def invalid(message, **details):
        return ImportFailure("invalid_inventory", message, **details)

    if not isinstance(inventory, dict) or inventory.get("schema_version") != 2:
        raise invalid("Expected a version 2 source inventory; older layouts require an explicit upgrade")
    if inventory.get("source_digest") != digest(inventory.get("sources")):
        raise invalid("Source digest does not match provenance records")
    files, seen = {}, set()
    for package in inventory["packages"]:
        package_id = identifier(package["id"])
        if package_id in seen:
            raise invalid("Duplicate package ID", package_id=package_id)
        seen.add(package_id)
        destination = relative(package["path"])
        if destination != package_path(package_id):
            raise invalid("Invalid or duplicate package destination", path=destination)
        if package_id == "user-preferences" and not is_preferences(package["entries"], package["files"]):
            raise invalid("Malformed user-preferences singleton")
        suppliers = set()
        for path, item in package["files"].items():
            if not _importable(package_id, relative(path)):
                raise invalid("Imported path is not a supported native or instruction asset", path=path)
            body = files[f"{destination}/{path}"] = decoded(item["content_base64"])
            if item["sha256"] != digest(body):
                raise invalid("Resource digest does not match its bytes", path=path)
            suppliers.add(item["provenance"]["source_id"])
        if "manifest_file" in package:
            manifest = decoded(package["manifest_file"]["content_base64"])
            if digest(manifest) != package["manifest_file"]["sha256"]:
                raise invalid("Bundle manifest digest does not match")
        else:
            manifest = yaml.safe_dump(
                {"schema_version": 1, **{key: package[key] for key in ("id", "name", "description", "entries", "native")},
                 "source": {"import_adapter": "v1.3-offline",
                            "sources": [record for record in inventory["sources"] if record["id"] in suppliers]}},
                sort_keys=True, allow_unicode=True).encode()
        files[destination + "/agentic.yaml"] = manifest
    return files


def three_way(previous, current, desired, paths, prefix=""):
    """``(changes, conflicts)`` of an update that may only touch files still equal to their ``previous`` digest."""
    changes, conflicts = [], []
    for path in sorted(paths):
        body, target, old = current.get(path), desired.get(path), previous.get(path)
        current_sha, target_sha = (None if data is None else digest(data) for data in (body, target))
        if current_sha == target_sha:
            continue
        if current_sha != old:
            conflicts.append({"path": prefix + path, "code": "local_modification", "previous_sha256": old,
                              "current_sha256": current_sha, "desired_sha256": target_sha})
            continue
        change = {"op": "create" if body is None else "delete" if target is None else "edit", "path": prefix + path}
        if body is not None:
            change["expected_sha256"] = current_sha
        if target is not None:
            change["content_base64"] = encoded(target)
        changes.append(change)
    return changes, conflicts


def build_import_plan(inventory, existing_files=None, previous_import=None):
    """``existing_files`` holds actual bytes, text or ``{content_base64}``, and goes together with ``previous_import``."""
    desired = _desired(inventory)
    existing = {} if existing_files is None else _files(existing_files)
    if existing_files is not None and previous_import is None:
        raise ImportFailure("previous_import_required", "Updates require the explicit previous import manifest")
    if previous_import is not None and existing_files is None:
        raise ImportFailure("existing_files_required", "Updates require the explicit current file snapshot")
    previous = {} if previous_import is None else _validate_manifest(previous_import)
    changes, conflicts = three_way(previous, existing, desired, {*previous, *desired})
    return sealed({
        "schema_version": 1, "packages": deepcopy(inventory["packages"]), "bindings": deepcopy(inventory["bindings"]),
        "coverage": deepcopy({**inventory["coverage"], "diagnostics": inventory["diagnostics"]}),
        "changes": changes, "conflicts": conflicts, "source_digest": inventory["source_digest"],
        "desired_files": {path: digest(body) for path, body in sorted(desired.items())},
        "existing_digest": digest({path: digest(body) for path, body in existing.items()}),
        "previous_import_digest": previous_import and previous_import["manifest_digest"]}, "plan_digest")


def import_manifest(plan):
    """The receipt that a later update takes as its ``previous_import``."""
    return sealed({"schema_version": 1, **{key: plan[key] for key in (
        "source_digest", "plan_digest", "previous_import_digest", "existing_digest")},
        "files": deepcopy(plan["desired_files"]), "bindings": deepcopy(plan["bindings"])}, "manifest_digest")


def apply_import_plan(layer, plan, attribution):
    if not isinstance(plan, dict) or plan.get("schema_version") != 1:
        raise ImportFailure("invalid_plan", "Expected a version 1 import plan")
    if plan.get("plan_digest") != digest(without(plan, "plan_digest")):
        raise ImportFailure("invalid_plan", "Import plan digest does not match")
    if plan.get("conflicts"):
        raise ImportFailure("import_conflict", "Import would overwrite locally owned content", conflicts=plan["conflicts"])
    if plan.get("coverage", {}).get("complete") is not True:
        raise ImportFailure("incomplete_coverage", "Resolve inventory diagnostics before applying this plan",
                            coverage=plan.get("coverage"))
    changes = plan["changes"]
    return {"result": layer.authoring.apply(attribution=attribution, changes=changes) if changes else None,
            "no_op": not changes, "import_manifest": import_manifest(plan)}
