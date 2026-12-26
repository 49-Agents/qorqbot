from copy import deepcopy
import hashlib
import os
import sqlite3
import stat

from qorqut.posix_files import immutable_database_uri
from qorqut.private_files import read_private_file
from qorqut_agentic.layout import AREAS as _AREAS
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from . import installation, managed_sources
from .installation import OPTIONAL, REQUIRED_REFS, RETIRED, prepare_installation
from .layout_git import _index_entries
from .layout_inspection import MAX_AREA_BYTES, MAX_DATABASE_BYTES, catalog_issues, inspect_git, inspect_runtime, load_memory_catalog, read_legacy_tree
from .layout_intent import _read_index, body_of
from .layout_upgrade import active_inventory, instance_identity, missing_assets, read_areas
from .plans import _desired, _validate_manifest
from .provisioning import plan as provision_plan
from .support import digest, encoded, is_hex, read_chunks, signature, without
from .upgrade import (_conflict, _installed_selection, _profile_grants, _requested_selection, history_directory, history_snapshot, public_plan,
                      read_binding)

_ROWS = 100000
# Binding key: (folder below the authoring root, key of the prepared seed).
SEED_FOLDERS = {"management_seed": ("operations/agentic-management", "seed"), "overseer_seed": ("overseer/overseer", "overseer_seed")}


def _invalid(message, **details):
    return DomainError("invalid_plan", message, details=details or None)


def plan_digest(plan):
    return digest(without(plan, "plan_digest", "_prepared", "grants", "evidence"))


def _evidence_paths(paths, sha):
    return {kind: str(history_directory(paths) / f"managed-{kind}-{sha}.json") for kind in ("intent", "journal")}


def validate_plan(paths, plan):
    """The plan is unchanged and belongs to this instance's history folder."""
    if not isinstance(plan, dict) or plan.get("kind") != "agentic_managed_update_v2" or plan.get("schema_version") != 2:
        raise _invalid("Invalid managed update plan")
    sha = plan.get("plan_digest")
    if not is_hex(sha) or plan_digest(plan) != sha:
        raise _invalid("Managed update plan digest changed")
    if plan.get("evidence") != _evidence_paths(paths, sha):
        raise _invalid("Managed update evidence paths changed")
    return True


def _compare(previous, desired, current, metadata):
    """``(changes, local edits that are kept, conflicts)`` from the previous supplier digests, the wanted and the present bytes."""
    changes, preserved, conflicts = [], [], []
    for path in sorted({*previous, *desired}):
        old, body, target = previous.get(path), current.get(path), desired.get(path)
        actual, wanted = (None if data is None else digest(data) for data in (body, target))
        if actual == wanted:
            continue
        if actual == old:
            change = {"op": "delete" if target is None else "create" if body is None else "edit", "path": path, "expected_sha256": actual}
            if body is not None:
                change["mode"] = metadata[path]["mode"]
            if target is not None:
                change.update(content_base64=encoded(target), desired_sha256=wanted)
            changes.append(change)
            continue
        difference = {"path": path, "previous_sha256": old, "current_sha256": actual}
        if wanted == old:
            preserved.append(difference)
        else:
            conflicts.append({"code": "local_upstream_conflict", **difference, "desired_sha256": wanted})
    return changes, preserved, conflicts


def _compare_inventory(connection, state, files):
    rows = connection.execute("SELECT substr(path,1,4097), substr(sha256,1,65), size FROM inventory "
                              f"ORDER BY path LIMIT {_ROWS + 1}").fetchall()
    if len(rows) > _ROWS:
        state["conflicts"].append({"code": "runtime_inventory_limit"})
        return
    if any(len(path) > 4096 or not is_hex(sha) for path, sha, _ in rows):
        state["conflicts"].append({"code": "invalid_runtime_inventory"})
        return
    # The feed also observes files outside the authored areas; the fingerprint of the database covers those.
    observed = {path: {"sha256": sha, "bytes": size} for path, sha, size in rows if path.split("/", 1)[0] in _AREAS}
    actual = {path: {"sha256": digest(body), "bytes": len(body)} for path, body in files.items()}
    state["inventory_sha256"], state["authored_inventory_sha256"] = digest(observed), digest(actual)
    state["feed_sequence"] = connection.execute("SELECT COALESCE(MAX(sequence), 0) FROM changes").fetchone()[0]
    state["conflicts"].extend({"code": "unobserved_inventory_divergence", "path": path} for path in sorted({*observed, *actual})
                              if observed.get(path) != actual.get(path))


def _state_evidence(paths, state, files):
    """Add to an inspected ``state`` the feed position and the comparison of the runtime inventory with ``files``."""
    if not state["inspected"] or state["conflicts"] or state["migration_required"]:
        return
    changed = OSError("runtime database changed during inspection")
    descriptor = private_files.open_read(paths.agentic_runtime, "state.sqlite3")
    try:
        before, hasher = os.fstat(descriptor), hashlib.sha256()
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_DATABASE_BYTES:
            raise OSError("unsafe runtime database")
        for chunk in read_chunks(descriptor, MAX_DATABASE_BYTES, changed):
            hasher.update(chunk)
        if {"sha256": hasher.hexdigest(), "bytes": before.st_size} != state["database_fingerprint"]:
            raise changed
        connection = sqlite3.connect(immutable_database_uri(descriptor), uri=True)
        try:
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
            _compare_inventory(connection, state, files)
        finally:
            connection.close()
        if signature(os.fstat(descriptor)) != signature(before):
            raise changed
    finally:
        os.close(descriptor)


def _retirement(retire_extensions, installed):
    if (not isinstance(retire_extensions, (list, tuple, set)) or not retire_extensions
            or not all(isinstance(item, str) and item for item in retire_extensions)):
        raise _invalid("retire_extensions must be a non-empty explicit list of extension IDs")
    removed = set(retire_extensions)
    if removed - RETIRED:
        raise _invalid("Only an extension the code table retires can be retired", not_retired=sorted(removed - RETIRED))
    if removed - set(installed):
        raise _conflict("A retired extension must be in the installed selection", not_installed=sorted(removed - set(installed)))
    return [value for value in installed if value not in removed]


def _retired_paths(record, retired):
    """``(asset destinations, package folder prefixes)`` that the record holds for the retired owners."""
    inventory = record.get("inventory") or {}
    sources = {source for owner in retired if owner in OPTIONAL for source in OPTIONAL[owner]["sources"]}
    return ({asset["destination"] for asset in inventory.get("assets", ())
             if asset.get("source_id") in sources and isinstance(asset.get("destination"), str)},
            tuple(sorted(f"plugins/{package['id']}/" for package in inventory.get("packages", ())
                         if package.get("native", {}).get("owner") in retired)))


def _require_retirable(record, retired, plan):
    """Refuse a retirement whose export still supplies the extension or whose plan has a conflict, such as an edited file."""
    target = plan.get("target_inventory") or {}
    supplied = {key: {name for owner in retired if owner in OPTIONAL for name in OPTIONAL[owner][key]} for key in ("sources", "packages")}
    remaining = {key: sorted(names & {row["id"] for row in target.get(key, ())}) for key, names in supplied.items()}
    if any(remaining.values()):
        raise _conflict("The export still supplies the retired extension; a retirement needs an export without it",
                        **remaining, retired_extensions=list(retired))
    destinations, folders = _retired_paths(record, retired)
    conflicts = list(plan.get("conflicts") or ())
    edited = sorted(item["path"] for item in conflicts
                    if item.get("code") == "local_upstream_conflict" and isinstance(item.get("path"), str)
                    and (item["path"] in destinations or item["path"].startswith(folders)))
    if edited:
        raise _conflict("A file of the retired extension was edited locally and is refused, not kept or deleted: " + edited[0],
                        paths=edited, retired_extensions=list(retired))
    if conflicts:
        raise _conflict("The retirement plan has unresolved conflicts", conflicts=conflicts, retired_extensions=list(retired))


def prepare(paths, export_root, selected_extensions=None, *, acknowledge_grants=False, install_extensions=False, retire_extensions=None):
    """The read-only plan of an update; what forbids it is a conflict in the plan, and a wrong request is refused."""
    record, record_sha = read_binding(paths)
    installed, retired = _installed_selection(record), None
    if retire_extensions is not None:
        if install_extensions:
            raise _conflict("An extension install and an extension retirement cannot be one operation")
        if selected_extensions is not None:
            raise _conflict("A retirement defines the new selection; do not request one as well")
        selected = _retirement(retire_extensions, installed)
        retired = sorted(set(installed) - set(selected))
    else:
        selected = installed if selected_extensions is None else _requested_selection(selected_extensions)
        if selected != installed and not (install_extensions is True and set(installed) < set(selected)):
            raise _conflict("Changing the installed extension selection requires a separate operation",
                            selected_extensions=installed, requested_extensions=selected)
    # Without a requested selection the ids are recorded ones, of which a retired one may stay until its own retirement.
    prepared = prepare_installation(export_root, selected, _historical=selected_extensions is None)
    if not isinstance(record.get("inventory"), dict) or record["inventory"].get("schema_version") != 2:
        raise DomainError("agentic_installation_invalid", "A current schema-2 layout is a separate prerequisite")
    try:
        with installation._validated_installed_binding(paths, timeout=10, offline_read_only=True) as bound:
            if bound != record or read_binding(paths)[1] != record_sha:
                raise ValueError("Binding changed during preparation")
            plan = _prepare_locked(paths, record, record_sha, prepared, acknowledge_grants, retired)
            if retired is not None:
                _require_retirable(record, retired, plan)
            return plan
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError("agentic_installation_invalid", f"Current installation is a separate prerequisite: {exc}") from exc


def _native_refs(inventory):
    """What the catalogue must hold for the enabled bindings, as ``REQUIRED_REFS``."""
    kinds = {f"{package['id']}/{entry['id']}": entry["kind"] for package in inventory["packages"] for entry in package["entries"]}
    return {ref: (kinds[ref], None) for binding in inventory["bindings"] if binding["enabled"]
            for ref in (*binding["entry_refs"], *(skill["canonical_entry"] for skill in binding.get("skills", ())))}


def _catalogue_conflicts(record, prepared, target, files, projected):
    conflicts = []
    try:
        states = [("current_catalogue_", record["inventory"], record["selected_extensions"], files),
                  ("catalogue_", target, prepared["selected_extensions"], projected)]
        catalogues = [load_memory_catalog(found) for *_, found in states]
        active = [active_inventory(inventory, catalogue, selected) for (_, inventory, selected, _), catalogue in zip(states, catalogues)]
        required = [{**REQUIRED_REFS, **_native_refs(inventory)} for inventory in active]
        for (prefix, *_, found), catalogue, refs in zip(states, catalogues, required):
            conflicts.extend({"code": prefix + issue["code"], "detail": issue} for issue in catalog_issues(catalogue, found, required_refs=refs))
        missing_assets(conflicts, "missing_required_projected_asset", active[1], projected)
    except Exception as exc:
        conflicts.append({"code": "invalid_projected_catalog", "reason": str(exc)})
    return conflicts


def _content_plan(record, prepared, target, comparison, files, metadata):
    """``(previous files, import block, seed blocks, changes, local edits, conflicts)`` from captured data alone."""
    def supplier_managed(found):
        return {path: value for path, value in found.items() if not path.startswith("user-preferences/")}

    def rebased(found):
        return {path: comparison["files"].get(path, sha) for path, sha in found.items()}

    previous, desired, manifest = _validate_manifest(record["import_manifest"]), _desired(target), record["import_manifest"]
    changes, preserved, issues = _compare(rebased(supplier_managed(previous)), supplier_managed(desired), files, metadata)
    imported = {"previous_supplier_digest": manifest["manifest_digest"], "previous_manifest": deepcopy(manifest),
                "existing_digest": digest({path: digest(files[path]) for path in {*previous, *desired} if path in files}),
                "desired_files": {path: digest(body) for path, body in sorted(desired.items())}, "bindings": deepcopy(target["bindings"]),
                "source_digest": target["source_digest"], "changes": [*changes], "preserved_local_paths": [*preserved], "conflicts": [*issues]}
    conflicts, blocks = [*issues], {}
    source = next(row for row in prepared["inventory"]["sources"] if row["id"] == "roles")
    for key, (folder, name) in SEED_FOLDERS.items():
        old = rebased({f"{folder}/{path}": sha for path, sha in record[key]["files"].items()})
        edits, local, issues = _compare(old, {f"{folder}/{path}": body for path, body in prepared[name].items()}, files, metadata)
        desired = {"source_id": "roles", "source_manifest_sha256": prepared["source_manifest_sha256"], "supplier_commit": source.get("commit"),
                   "supplier_tree": source.get("tree"), "resource": folder,
                   "files": {path: digest(body) for path, body in sorted(prepared[name].items())}}
        blocks[key] = {"previous_provenance": deepcopy(record[key]), "desired": desired, "changes": edits, "preserved_local_paths": local,
                       "conflicts": issues}
        changes += edits
        preserved += local
        conflicts += issues
    changes.sort(key=lambda change: change["path"])
    if len({change["path"] for change in changes}) != len(changes):
        conflicts.append({"code": "overlapping_supplier_paths"})
    projected = dict(files)
    for change in changes:
        if change["op"] == "delete":
            projected.pop(change["path"], None)
        else:
            projected[change["path"]] = body_of(change)
    conflicts += _catalogue_conflicts(record, prepared, target, files, projected)
    return previous, imported, blocks, changes, preserved, conflicts


def preservation(metadata, changes, preserved):
    changed = {change["path"] for change in changes}
    return {"files": {path: value for path, value in sorted(metadata.items()) if path not in changed}, "local_edits": preserved}


def _authored(paths, conflicts):
    root, metadata = paths.agentic_root, {}
    files = read_areas(root, conflicts, metadata)
    if os.path.lexists(root / "packages"):
        legacy, issues = read_legacy_tree(root)
        conflicts.extend(issues)
        if legacy:
            conflicts.append({"code": "legacy_packages_with_current_inventory", "path": "packages"})
    if sum(item["bytes"] for item in metadata.values()) > MAX_AREA_BYTES:
        conflicts.append({"code": "authored_limit_exceeded"})
    return files, metadata


def _git(paths, conflicts):
    git = inspect_git(paths.agentic_root, entire_worktree=True)
    conflicts.extend(git["conflicts"])
    branch = git.get("branch")
    if not isinstance(branch, str) or not branch.startswith("refs/heads/") or branch == "refs/heads/":
        conflicts.append({"code": "selected_branch_required", "branch": branch})
    if git["dirty"]:
        conflicts.append({"code": "dirty_git_worktree", "paths": git["dirty"]})
    if git["index_sha256"] and not git["conflicts"]:
        try:
            if any(unchanged for *_, unchanged in _index_entries(_read_index(paths.agentic_root, git["index_sha256"])).values()):
                conflicts.append({"code": "git_assume_unchanged_unsupported"})
        except Exception as exc:
            conflicts.append({"code": "git_index_inspection_failed", "reason": str(exc)})
    return git


def _state(paths, instance_id, files, conflicts):
    state = inspect_runtime(paths.agentic_runtime, paths.agentic_root, instance_id)
    try:
        _state_evidence(paths, state, files)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        state["conflicts"].append({"code": "runtime_inventory_inspection_failed", "reason": str(exc)})
    if state["migration_required"]:
        state["conflicts"].append({"code": "runtime_migration_required"})
    conflicts.extend(state["conflicts"])
    return state


def _check_snapshot(path, record_sha, conflicts):
    if os.path.lexists(path):
        try:
            if digest(read_private_file(path, max_bytes=installation.MAX_RECORD)) != record_sha:
                conflicts.append({"code": "history_snapshot_mismatch", "path": str(path)})
        except Exception as exc:
            conflicts.append({"code": "unsafe_history_snapshot", "path": str(path), "reason": str(exc)})


def binding_blocks(paths, record, record_sha):
    """The plan's ``binding`` and ``history``."""
    return {"binding": {"current_version": record["version"], "target_version": 2, "instance_id": record["instance_id"],
                        "record_sha256": record_sha, "root": record["root"], "state": record["state"]},
            "history": {"directory": str(history_directory(paths)), "snapshot": str(history_snapshot(paths, record_sha)),
                        "sha256": record_sha}}


def _prepare_locked(paths, record, record_sha, prepared, acknowledge_grants, retired=None):
    """The plan for a binding that the caller holds validated under the lock; ``retired`` are the ids a retirement removes."""
    from .installation import REQUIRED_ROLES

    conflicts, before, after = [], record["selected_extensions"], prepared["selected_extensions"]
    comparison = managed_sources.comparison_baseline(paths, record)
    try:
        target = managed_sources.target_inventory(record["inventory"], prepared["inventory"], after, prepared["source_manifest_sha256"],
                                                  required_roles=REQUIRED_ROLES)
    except (DomainError, ValueError, KeyError, TypeError) as exc:
        conflicts.append({"code": "custom_inventory_conflict", "reason": str(exc)})
        target = prepared["inventory"]
    files, metadata = _authored(paths, conflicts)
    identity = instance_identity(paths, conflicts)
    git = _git(paths, conflicts)
    state = _state(paths, record["instance_id"], files, conflicts)
    previous, imported, blocks, changes, preserved, issues = _content_plan(record, prepared, target, comparison, files, metadata)
    conflicts.extend(issues)
    _check_snapshot(history_snapshot(paths, record_sha), record_sha, conflicts)
    provisioning = provision_plan(paths)
    conflicts.extend(provisioning["conflicts"])
    no_change = (record["inventory"] == target and record["source_manifest_sha256"] == prepared["source_manifest_sha256"]
                 and previous == imported["desired_files"] and not changes
                 and all(record[key]["files"] == block["desired"]["files"] for key, block in blocks.items())
                 and all(item["state"] != "missing" for item in provisioning["items"]))
    plan = {"schema_version": 2, "kind": "agentic_managed_update_v2", **binding_blocks(paths, record, record_sha),
            "export": {"root": prepared["export_root"], "source_manifest_sha256": prepared["source_manifest_sha256"]},
            "selected_extensions": after, "target_inventory": target, "import": imported, "comparison_baseline": comparison, **blocks,
            "preferences_seed": deepcopy(record["preferences_seed"]), "changes": changes,
            "preservation": preservation(metadata, changes, preserved), "identity": identity, "git": git, "state": state,
            "provisioning": provisioning, "grants": _profile_grants(paths, immutable=True), "acknowledge_grants": bool(acknowledge_grants),
            "conflicts": conflicts, "complete": not conflicts, "no_change": no_change and retired is None and after == before}
    if retired is not None:
        plan["extension_retire"] = {"before": before, "removed": sorted(retired)}
    elif after != before:
        if not set(before) < set(after):
            raise _conflict("An extension install can only add selections")
        plan["extension_install"] = {"before": before, "added": sorted(set(after) - set(before))}
    plan["plan_digest"] = plan_digest(plan)
    return {**plan, "evidence": _evidence_paths(paths, plan["plan_digest"]), "_prepared": prepared}
