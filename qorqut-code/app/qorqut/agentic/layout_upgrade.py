import os
from pathlib import Path
from types import SimpleNamespace

from qorqut_agentic.layout import AREAS
from qorqut_operations.contracts import DomainError

from . import installation
from .layout_inspection import (MAX_AREA_BYTES, container_of, inspect_git, inspect_runtime, legacy_destination, load_memory_catalog,
                                read_legacy_tree, retained_layout_inventory, transform_inventory, transform_legacy, validate_catalog)
from .plans import _validate_manifest
from .support import crosses_link, digest, encoded, is_hex, is_instance_id, sealed
from .view import HostAgenticView

_REQUIRED_PACKAGES = {"agentic-management", "overseer", "imported-roles", "imported-host-builtins", "imported-email-management"}
_SEEDS = (("agentic-management", "management_seed"), ("overseer", "overseer_seed"))


def _add(conflicts, code, **details):
    conflicts.append({"code": code, **details})


def read_areas(root, conflicts, metadata=None):
    files = {}
    for area in AREAS:
        if os.path.lexists(root / area):
            found, issues = read_legacy_tree(root, area, metadata=metadata)
            files.update(found)
            conflicts.extend(issues)
    return files


def _catalogue_conflicts(conflicts, issues):
    for issue in issues:
        _add(conflicts, "catalogue_" + issue["code"], detail=issue)


def missing_assets(conflicts, code, inventory, files):
    for asset in inventory.get("assets", []):
        path = asset.get("destination")
        if (asset.get("enabled") and asset.get("kind") in ("instruction", "skill", "manifest", "metadata")
                and isinstance(path, str) and path not in files):
            _add(conflicts, code, path=path)


def instance_identity(paths, conflicts):
    result = {}
    for name, path in (("root", Path(paths.agentic_root)), ("state", Path(paths.agentic_runtime))):
        try:
            if not path.is_absolute() or crosses_link(path):
                raise OSError("unsafe instance path")
            info = path.stat(follow_symlinks=False)
            result[name] = {"device": info.st_dev, "inode": info.st_ino}
        except OSError as exc:
            _add(conflicts, "unsafe_instance_identity", path=str(path), reason=str(exc))
    return result


def active_inventory(inventory, catalogue, selected, valid=True):
    """``installation._active_inventory`` for a catalogue in memory instead of an open layer."""
    def validate(*, package_ids):
        return {"valid": valid, "packages": [{"id": key} for key in package_ids if key in catalogue.packages]}

    return installation._active_inventory(SimpleNamespace(catalog=SimpleNamespace(validate=validate)), inventory, set(selected))


def _check_current(paths, record, selected, conflicts):
    """The conflicts of an installation that already has the current layout."""
    inventory = record["inventory"]
    try:
        installation._validate_binding(paths, record)
        HostAgenticView(None, inventory)
    except Exception as exc:
        _add(conflicts, "invalid_current_binding", reason=str(exc))
    files = read_areas(Path(paths.agentic_root), conflicts)
    issues = validate_catalog(files, required_refs=installation.REQUIRED_REFS)
    _catalogue_conflicts(conflicts, issues)
    try:
        active = active_inventory(inventory, load_memory_catalog(files), selected, not issues)
        HostAgenticView(None, active)
        missing_assets(conflicts, "missing_required_current_asset", active, files)
    except Exception as exc:
        _add(conflicts, "invalid_current_activation", reason=str(exc))


def _check_legacy(record, inventory, mapped, legacy, target, conflicts):
    try:
        _validate_manifest(record.get("import_manifest"))
        HostAgenticView(None, target)
    except (DomainError, ValueError, KeyError, TypeError) as exc:
        _add(conflicts, "invalid_target_inventory_or_receipt", reason=str(exc))
    installed = {path.split("/")[1] for path in legacy if path.count("/") >= 2}
    for package in sorted(_REQUIRED_PACKAGES - installed):
        _add(conflicts, "missing_required_package", path="packages/" + package)
    roles = [binding for binding in inventory.get("bindings", []) if binding.get("kind") == "role" and binding.get("enabled")]
    for role in sorted(installation.STORED_REQUIRED_ROLES - {binding.get("native_id") for binding in roles}):
        _add(conflicts, "missing_required_native_role", native_id=role)
    for binding in roles:
        source, package = binding.get("manifest_path"), binding.get("package_id")
        path = f"packages/{package}/native/{source}" if isinstance(source, str) and isinstance(package, str) else ""
        if path not in legacy:
            _add(conflicts, "missing_required_native_manifest", path=path, native_id=binding.get("native_id"))
    missing_assets(conflicts, "missing_required_installed_asset", retained_layout_inventory(inventory, mapped), legacy)


def _absent_files(record, legacy, conflicts):
    """The recorded files that the owner removed, with the place each would have now; None for a malformed receipt."""
    recorded = (record.get("import_manifest") or {}).get("files", {})
    if not isinstance(recorded, dict):
        _add(conflicts, "malformed_import_manifest")
        return None
    recorded = dict(recorded)
    for package, key in _SEEDS:
        seed = record.get(key)
        if seed is None:
            continue
        if not isinstance(seed, dict) or not isinstance(seed.get("files"), dict):
            _add(conflicts, "malformed_seed_provenance", package_id=package)
            continue
        for path, sha in seed["files"].items():
            if isinstance(path, str) and is_hex(sha):
                recorded[f"packages/{package}/{path}"] = sha
            else:
                _add(conflicts, "malformed_seed_provenance", package_id=package)
    absent = []
    for path in sorted(recorded.keys() - legacy.keys()):
        try:
            area, *parts = path.split("/", 2)
            if len(parts) < 2 or area != "packages":
                raise ValueError("not a legacy package path")
            absent.append({"old_path": path, "new_path": legacy_destination(*parts), "recorded_sha256": recorded[path]})
        except ValueError as exc:
            _add(conflicts, "unmappable_deleted_path", path=path, reason=str(exc))
    return absent


def _plan_move(paths, record, prepared, plan, conflicts):
    """Add to ``plan`` the relocation of every installed file from the legacy layout."""
    inventory, root, preservation = record["inventory"], Path(paths.agentic_root), plan["preservation"]
    metadata = {}
    legacy, issues = read_legacy_tree(root, metadata=metadata)
    plan["legacy_authored_files"] = dict(sorted(metadata.items()))
    mapped = transform_legacy(legacy)
    plan["target_inventory"], inventory_conflicts = transform_inventory(inventory, mapped)
    conflicts += [*issues, *mapped["conflicts"], *inventory_conflicts]
    _check_legacy(record, inventory, mapped, legacy, plan["target_inventory"], conflicts)
    for key in ("path_map", "ref_map", "rewrites"):
        plan[key] = mapped[key]
    files, metadata = mapped["files"], {}
    existing = read_areas(root, conflicts, metadata)
    plan["existing_authored_files"] = dict(sorted(metadata.items()))
    if sum(item["bytes"] for item in metadata.values()) > MAX_AREA_BYTES:
        _add(conflicts, "existing_authored_limit_exceeded")
    occupied, moved = ({container_of(path) for path in found} for found in (existing, files))
    for container in sorted(occupied & moved):
        _add(conflicts, "destination_conflict", path=container)
    seed = {}
    if "user-preferences" not in occupied | moved:
        for path, body in sorted(prepared["preferences_seed"].items()):
            files["user-preferences/" + path] = body
            seed[path] = digest(body)
    supplier = next((source for source in prepared.get("inventory", {}).get("sources", []) if source.get("id") == "roles"), {})
    plan["preference_seed"] = {
        "source_manifest_sha256": prepared["source_manifest_sha256"],
        "resource": "qorqut-agentic/src/qorqut_agentic/resources/defaults/user-preferences",
        "supplier_commit": supplier.get("commit"), "supplier_tree": supplier.get("tree"), "files": seed} if seed else None
    preservation["preference_origin"] = "verified_export_seed" if seed else "preserved_existing"
    _catalogue_conflicts(conflicts, validate_catalog({**existing, **files}))
    plan["files"] = {path: {"sha256": digest(body), "content_base64": encoded(body)} for path, body in sorted(files.items())}
    preservation["legacy_file_count"] = len(legacy)
    preservation["original_import_manifest"] = record.get("import_manifest")
    preservation["original_seed_provenance"] = {
        key: record[key] for key in ("management_seed", "overseer_seed", "preferences_seed") if key in record}
    absent = _absent_files(record, legacy, conflicts)
    if absent is not None:
        preservation["locally_absent_files"] = absent


def prepare_layout(paths, record, record_sha256, prepared):
    """The complete reviewable plan of the move from the legacy layout, with every state that forbids it as a conflict."""
    inventory, root, conflicts = record.get("inventory"), Path(paths.agentic_root), []
    schema = inventory.get("schema_version") if isinstance(inventory, dict) else None
    effects = []
    plan = {
        "schema_version": 2, "kind": "agentic_layout_v2", "layout_change": schema == 1,
        "binding": {"version": record["version"], "record_sha256": record_sha256,
                    **{key: record.get(key) for key in ("instance_id", "root", "state", "source_manifest_sha256")}},
        "export": {"root": prepared["export_root"], "source_manifest_sha256": prepared["source_manifest_sha256"]},
        "selected_extensions": prepared["selected_extensions"],
        "preservation": {"historical_records": "unchanged", "profiles_credentials_sessions": "unchanged",
                         "approved_legacy_plans": "pre-merge plans require owner replanning under current rules",
                         "merged_applications": "unsettled merged applications must settle before relocation",
                         "effects": effects},
        "path_map": {}, "ref_map": {}, "rewrites": [], "files": {}, "target_inventory": None}
    if schema not in (1, 2):
        _add(conflicts, "unsupported_inventory_schema")
    elif record.get("inventory_sha256") != digest(inventory):
        _add(conflicts, "inventory_digest_mismatch")
    if not is_instance_id(record.get("instance_id")):
        _add(conflicts, "invalid_instance_id")
    plan["identity"] = instance_identity(paths, conflicts)
    plan["state"] = inspect_runtime(paths.agentic_runtime, root, record.get("instance_id"))
    plan["git"] = inspect_git(root)
    conflicts += [*plan["state"]["conflicts"], *plan["git"]["conflicts"]]
    if plan["state"]["migration_required"]:
        effects.append("required runtime schema migration")
    if schema == 1:
        effects.append("future current inventory and change-feed refresh")
        _plan_move(paths, record, prepared, plan, conflicts)
    elif os.path.lexists(root / "packages"):
        legacy, issues = read_legacy_tree(root)
        conflicts += issues
        if legacy:
            _add(conflicts, "legacy_packages_with_current_inventory", path="packages")
    if schema == 2:
        _check_current(paths, record, prepared["selected_extensions"], conflicts)
    return sealed({**plan, "conflicts": conflicts, "complete": not conflicts}, "plan_digest")
