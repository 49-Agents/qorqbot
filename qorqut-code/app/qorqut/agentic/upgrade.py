import json
import os
from pathlib import Path
import sqlite3
import stat

from qorqut.posix_files import immutable_database_uri
from qorqut.private_files import fsync_directory, read_private_file, require_private_directory
from qorqut_agentic import AgenticLayer
from qorqut_agentic.changes import normalize_attribution
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from .installation import (IDENTITY, MAX_RECORD, OPTIONAL, OVERSEER_REFS, RECORD, RETIRED, _open_record, _seed_provenance,
                           current_seed_files, open_installation, prepare_installation)
from .plans import apply_import_plan, build_import_plan, three_way
from .provisioning import apply as provision_apply, plan as provision_plan
from .support import canonical, crosses_link, digest, is_instance_id, relative, sealed, unique, without

_replace = _snapshot_replace = os.replace
BINDING_VERSION = 2
HISTORY_DIRECTORY = "agentic-layer-history"
MAX_SNAPSHOT_BYTES = 96 * 1024 * 1024
REQUIRED_CAPABILITIES = ("read_agent_experience", "manage_agentic_layer")
# Every id a binding may have recorded. The ones that OPTIONAL lacks give no instructions here; none may be removed.
SELECTION_IDS = frozenset({*OPTIONAL, "google_calendar", "google", "treg", "openrouter", "slack", "email-management",
                           "agent-terminal-control"})


def _invalid_binding(message, **details):
    return DomainError("agentic_installation_invalid", message, details=details or None)


def _conflict(message, **details):
    return DomainError("operation_conflict", message, details=details or None)


def _unique(pairs):
    return unique(pairs, lambda key: ValueError("duplicate JSON key"))


def read_binding_bytes(paths):
    return read_private_file(paths.instance_root / "config" / RECORD, max_bytes=MAX_RECORD)


def read_binding(paths):
    """``(record, sha256 of its exact bytes)``."""
    raw = read_binding_bytes(paths)
    try:
        record = json.loads(raw, object_pairs_hook=_unique)
    except ValueError as exc:
        raise _invalid_binding("The host<->module binding is not valid JSON") from exc
    if not isinstance(record, dict) or record.get("version") not in (1, 2):
        raise _invalid_binding("Unsupported host<->module binding version")
    if (record.get("root"), record.get("state")) != (str(paths.agentic_root), str(paths.agentic_runtime)):
        raise _invalid_binding("The binding paths differ from this instance")
    return record, digest(raw)


def history_directory(paths):
    return paths.instance_root / "config" / HISTORY_DIRECTORY


def history_snapshot(paths, record_sha256):
    return history_directory(paths) / f"{record_sha256}.json"


def retain_prior_binding(paths, raw, record_sha256):
    """Keep the replaced binding's exact bytes; an identical copy is reused and a different one refused."""
    if digest(raw) != record_sha256:
        raise _conflict("The prior binding changed since preparation", expected_sha256=record_sha256)
    require_private_directory(paths.instance_root / "config")
    directory = require_private_directory(history_directory(paths), create=True)
    target = directory / f"{record_sha256}.json"
    created = not os.path.lexists(target)
    if created:
        temporary = _write_private_temp(directory, raw)
        try:
            _snapshot_replace(temporary, target)
            fsync_directory(directory)
        finally:
            temporary.unlink(missing_ok=True)
    if read_private_file(target, max_bytes=MAX_RECORD) != raw:
        raise _conflict("The retained prior binding snapshot does not match the prior binding" if created else
                        "A retained prior binding snapshot exists with different bytes; refusing to overwrite it", snapshot=str(target))
    return {"snapshot": str(target), "sha256": record_sha256, "created": created}


def _tempfile(directory, prefix=".agentic-layer.", suffix=""):
    descriptor, name = private_files.make_temporary_file(folder=directory, prefix=prefix, suffix=suffix)
    private_files.set_private(name, mode=0o600)
    return descriptor, name


def _write_private_temp(directory, raw, *, prefix=".agentic-layer.", suffix=""):
    """A flushed 0600 file in ``directory``, for the caller to move into place."""
    descriptor, name = _tempfile(directory, prefix, suffix)
    path = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def inventory_paths(inventory):
    """Every path a first-layout import of the inventory writes."""
    return {f"packages/{package['id']}/{path}" for package in inventory["packages"] for path in package["files"]}


def _snapshot(paths, inventory, previous_files):
    """The current bytes of the files that an update of the import could touch."""
    result, total = {}, 0
    for name in sorted(inventory_paths(inventory) | set(previous_files)):
        path = paths.agentic_root / relative(name)
        if path.is_symlink():
            raise _invalid_binding(f"The authored tree crosses a symbolic link at {name}")
        if path.is_file():
            result[name] = path.read_bytes()
            total += len(result[name])
            if total > MAX_SNAPSHOT_BYTES:
                raise DomainError("limit_exceeded", "The authored tree is larger than the offline upgrade bound")
    return result


def _state_status(paths):
    try:
        AgenticLayer.open(paths.agentic_root, paths.agentic_runtime)
    except Exception as exc:
        code = getattr(exc, "code", None)
        migration = code == "migration_required"
        reason = "module state requires an explicit offline schema migration" if migration else code or type(exc).__name__
        return {"migration_required": migration, "openable": False, "reason": reason}
    return {"migration_required": False, "openable": True, "reason": None}


def _open_immutable(database):
    """A descriptor for SQLite's immutable mode, which makes no sidecar file but cannot see an unfinished WAL either."""
    if not database.is_absolute() or crosses_link(database.parent):
        raise OSError("unsafe database path")
    wal = database.with_name(database.name + "-wal")
    if os.path.lexists(wal):
        info = private_files.stat_folder(wal)
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            raise OSError("database WAL requires offline checkpoint")
    descriptor = private_files.open_read(database.parent, database.name, nonblock=True)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024 * 1024:
        os.close(descriptor)
        raise OSError("unsafe or oversized database")
    return descriptor


def _active_profiles(database, immutable):
    descriptor = _open_immutable(database) if immutable else None
    try:
        connection = sqlite3.connect(immutable_database_uri(descriptor) if immutable else database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            column, bound = "profile_json", ""
            if immutable:
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
                column, bound = "substr(profile_json,1,1048577)", " LIMIT 101"
            rows = connection.execute(
                f"SELECT agent_id,{column},revision FROM agent_profiles WHERE status='active' ORDER BY agent_id{bound}").fetchall()
        finally:
            connection.close()
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if immutable and (len(rows) > 100 or any(len(text or "") > 1048576 for _, text, _ in rows)):
        raise ValueError("profile limit exceeded")
    return rows


def _profile_grants(paths, *, immutable=False):
    """What the one active Learning Applier still has to be granted by the owner; only read, never changed.

    ``immutable`` reads the stopped host's database with bounds and without creating a file."""
    required, database = list(REQUIRED_CAPABILITIES), paths.database

    def unknown(reason):
        return {"agent_id": None, "required": required, "missing": [], "reason": reason}

    if not database.is_file() or database.is_symlink():
        return unknown("No installed operational database was found for grant inspection")
    try:
        rows = _active_profiles(database, immutable)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return unknown("Grant inspection could not read the profile: " + type(exc).__name__)
    holders = []
    for agent_id, text, revision in rows:
        try:
            profile = json.loads(text)
        except ValueError:
            continue
        if (profile.get("role") or {}).get("id") == "learning-applier":
            holders.append((agent_id, (profile.get("scope") or {}).get("global_capabilities") or (), revision))
    if len(holders) != 1:
        return unknown("No single active Learning Applier role holder is registered")
    agent_id, held, revision = holders[0]
    missing = [name for name in required if name not in held]
    return {"agent_id": agent_id, "profile_revision": revision, "required": required, "held": sorted(set(held)), "missing": missing,
            "instruction": "Grant the missing capabilities to this existing profile explicitly with the owner's agents_update; "
                           "the offline upgrade never changes live permissions" if missing else
                           "The active Overseer profile already holds the required capabilities"}


def _installed_selection(record):
    value = record.get("selected_extensions")
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value) or value != sorted(set(value)):
        raise _invalid_binding("The binding's recorded extension selection is malformed")
    unknown = sorted(set(value) - SELECTION_IDS)
    if unknown:
        raise _invalid_binding("The binding records unsupported optional-extension selection entries", unsupported_extensions=unknown)
    return value


def _requested_selection(selected_extensions):
    if (not isinstance(selected_extensions, (list, tuple, set))
            or not all(isinstance(item, str) and item for item in selected_extensions)):
        raise DomainError("invalid_plan", "selected_extensions must be an explicit list of extension IDs")
    selected = set(selected_extensions)
    for refused, message, key in (
            (selected - SELECTION_IDS, "Unknown optional-extension selection entries", "unsupported_extensions"),
            (selected & RETIRED, "Retired extension selection cannot be newly selected", "retired_extensions")):
        if refused:
            raise DomainError("invalid_plan", message, details={key: sorted(refused)})
    return sorted(selected)


def prepare_upgrade(paths, export_root, selected_extensions=None, *, acknowledge_grants=False, retire_extensions=None):
    """The read-only plan of an upgrade to the export; every state that forbids it is a conflict in the plan.

    An omitted ``selected_extensions`` keeps the recorded selection. Only the managed update (inventory schema 2) can
    change it, or drop the ids in ``retire_extensions``."""
    record, record_sha256 = read_binding(paths)
    inventory = record.get("inventory")
    schema = inventory.get("schema_version") if isinstance(inventory, dict) else None
    if schema == 2:
        from .managed_plan import prepare
        return prepare(paths, export_root, selected_extensions, acknowledge_grants=acknowledge_grants, retire_extensions=retire_extensions)
    if retire_extensions is not None:
        raise _conflict("Retiring an extension selection requires the managed schema-2 update path")
    installed = _installed_selection(record)
    if selected_extensions is not None:
        requested = _requested_selection(selected_extensions)
        if requested != installed:
            raise _conflict(f"The offline upgrade preserves the installed optional-extension selection {installed!r}; refusing "
                            f"{requested!r}. Changing installed optional content requires a separate explicit installation/update.",
                            selected_extensions=installed, requested_extensions=requested)
    prepared = prepare_installation(export_root, installed, _historical=True)
    if schema == 1:
        from .layout_upgrade import prepare_layout
        return prepare_layout(paths, record, record_sha256, prepared)
    return _prepare_binding_upgrade(paths, export_root, record, record_sha256, prepared, acknowledge_grants)


def _three_way(previous, current, desired, prefix):
    return three_way(previous, current, desired, {*previous, *current, *desired}, prefix)


def plans_state(plan):
    """Whether the planned upgrade can run on the state: it opens, or only needs its schema migrated."""
    return plan["state"]["migration_required"] or plan["state"]["openable"]


def _unsafe_management_metadata(record):
    return not is_instance_id(record.get("instance_id"))


def _prepare_binding_upgrade(paths, export_root, record, record_sha256, prepared, acknowledge_grants):
    """The plan (schema_version 1) for a binding from before the versioned inventories."""
    recorded = {key: record.get(key, {}).get("files", {}) for key in ("management_seed", "overseer_seed")}
    if not all(isinstance(files, dict) for files in recorded.values()):
        raise _invalid_binding("The binding seed provenance is malformed")
    imported = record["import_manifest"]
    import_plan = build_import_plan(prepared["inventory"], previous_import=imported,
                                    existing_files=_snapshot(paths, prepared["inventory"], imported.get("files", {})))
    seeds, conflicts = {}, [*import_plan["conflicts"]]
    for key, package, desired in (("management_seed", "agentic-management", prepared["seed"]),
                                  ("overseer_seed", "overseer", prepared["overseer_seed"])):
        old, current = recorded[key], current_seed_files(paths, package)
        changes, refused = _three_way(old, current, desired, f"packages/{package}/")
        seeds[key] = {"previous": old, "previous_provenance": record.get(key), "desired": _seed_provenance(package, desired),
                      "changes": changes, "conflicts": refused}
        conflicts += refused
    provisioning, state = provision_plan(paths), _state_status(paths)
    conflicts += provisioning["conflicts"]
    plan = sealed({
        "schema_version": 1,
        "binding": {"current_version": record["version"], "target_version": BINDING_VERSION, "instance_id": record["instance_id"],
                    "record_sha256": record_sha256},
        "history": {"directory": str(history_directory(paths)), "snapshot": str(history_snapshot(paths, record_sha256)),
                    "sha256": record_sha256},
        "export": {"root": str(Path(export_root)), "source_manifest_sha256": prepared["source_manifest_sha256"]},
        "selected_extensions": prepared["selected_extensions"], "state": state, "import": import_plan, **seeds,
        "provisioning": provisioning, "grants": _profile_grants(paths), "acknowledge_grants": bool(acknowledge_grants),
        "conflicts": conflicts,
        "complete": not conflicts and not _unsafe_management_metadata(record) and plans_state({"state": state})},
        "plan_digest")
    return {**plan, "_prepared": prepared}


def public_plan(plan):
    """The part of a plan that is JSON and that the owner reviews."""
    return without(plan, "_prepared")


def apply_upgrade(paths, plan, *, attribution, acknowledge_grants=False):
    """Perform exactly the reviewed plan while the instance is stopped."""
    kind = plan.get("kind") if isinstance(plan, dict) else None
    if kind == "agentic_managed_update_v2":
        from .managed_update import apply
        return apply(paths, plan, attribution=attribution, acknowledge_grants=acknowledge_grants)
    if kind == "agentic_layout_v2":
        if plan.get("layout_change") is False:
            return _confirm_layout(paths, plan, attribution)
        from .layout_activation import apply
        return apply(paths, plan, attribution=attribution)
    if (not isinstance(plan, dict) or plan.get("schema_version") != 1 or "plan_digest" not in plan
            or not isinstance(attribution, dict)):
        raise DomainError("invalid_plan", "An explicit offline upgrade plan and attribution are required")
    inventory = read_binding(paths)[0].get("inventory")
    if not isinstance(inventory, dict) or inventory.get("schema_version") in (1, 2):
        raise DomainError("application_not_implemented", "Applying an agentic layout upgrade is not yet implemented")
    if digest(without(plan, "plan_digest", "_prepared")) != plan["plan_digest"]:
        raise DomainError("invalid_plan", "The offline upgrade plan digest changed")
    return _apply_binding_upgrade(paths, plan, attribution, acknowledge_grants)


def _confirm_layout(paths, plan, attribution):
    """Check again that the installed layout is already the planned one; nothing is written."""
    from .layout_intent import incomplete_intents
    from .layout_upgrade import prepare_layout

    normalize_attribution(attribution, trust="host_installer")
    if plan.get("schema_version") != 2 or digest(without(plan, "plan_digest")) != plan.get("plan_digest"):
        raise DomainError("invalid_plan", "The offline layout plan digest changed")
    with Store(paths.agentic_runtime).lock(exclusive=False, timeout=10):
        if incomplete_intents(paths):
            raise _conflict("An unfinished layout upgrade requires explicit offline resume")
        try:
            record, record_sha256 = read_binding(paths)
            prepared = prepare_installation(plan["export"]["root"], plan["selected_extensions"], _historical=True)
            current = prepare_layout(paths, record, record_sha256, prepared)
        except (KeyError, TypeError) as exc:
            raise DomainError("invalid_plan", "The offline layout plan is malformed") from exc
        if current != plan:
            raise _conflict("The instance changed since layout preparation")
        if current["conflicts"] or not current["complete"]:
            raise DomainError("import_conflict", "The offline layout plan has unresolved conflicts",
                              details={"conflicts": current["conflicts"]})
        return {"schema_version": 2, "kind": "agentic_layout_v2", "no_change": True, "plan_digest": plan["plan_digest"],
                "binding_sha256": plan["binding"]["record_sha256"]}


def _apply_binding_upgrade(paths, plan, attribution, acknowledge_grants):
    current = prepare_upgrade(paths, plan["export"]["root"], plan["selected_extensions"], acknowledge_grants=acknowledge_grants)
    recovered = current["plan_digest"] != plan["plan_digest"]
    # An interrupted attempt leaves fewer changes for the same inputs and targets; any other difference is refused.
    if recovered and (any(without(plan[key], "changes") != without(current[key], "changes")
                          for key in ("binding", "management_seed", "overseer_seed"))
                      or any(plan[key] != current[key] for key in ("export", "selected_extensions"))
                      or plan["grants"].get("agent_id") != current["grants"].get("agent_id")):
        raise _conflict("The instance changed since preparation; prepare the offline upgrade again")
    if current["conflicts"] or not current["complete"]:
        raise DomainError("import_conflict", "The offline upgrade has unresolved conflicts", details={"conflicts": current["conflicts"]})
    prepared, migrate = current["_prepared"], current["state"]["migration_required"]
    retained = retain_prior_binding(paths, read_binding_bytes(paths), current["history"]["sha256"])
    provisioned = provision_apply(paths)
    if migrate:
        AgenticLayer.migrate_state(paths.agentic_root, paths.agentic_runtime)
    layer = AgenticLayer.open(paths.agentic_root, paths.agentic_runtime, attribution_source="host_installer")
    if layer.instance_id != plan["binding"]["instance_id"]:
        raise _invalid_binding("The module instance identity changed before the upgrade")
    record, _ = read_binding(paths)
    if record["version"] != current["binding"]["current_version"]:
        raise _conflict("The binding changed since preparation")
    # Also when nothing is left to change: the receipt has to describe the new inventory.
    import_manifest = apply_import_plan(layer, current["import"], attribution)["import_manifest"]
    updated_packages = []
    for package, key in (("agentic-management", "management_seed"), ("overseer", "overseer_seed")):
        if current[key]["changes"]:
            layer.authoring.apply(attribution={**attribution, "reason": f"Offline upgrade of the packaged {package} guidance"},
                                  changes=current[key]["changes"])
            updated_packages.append(package)
    for ref in OVERSEER_REFS:
        layer.catalog.read_entry(ref)
    if not layer.catalog.validate()["valid"] or layer.recovery_required:
        raise _invalid_binding("The upgraded agentic catalog is invalid")
    status = layer.history.status()
    commit = status["head"] if status["clean"] else layer.history.commit(
        "Offline upgrade: packaged Overseer guidance and recorded seeds", author=IDENTITY)["commit"]
    updated = {
        "version": BINDING_VERSION, **{key: record[key] for key in ("instance_id", "root", "state", "initial_commit")},
        "inventory": prepared["inventory"], "inventory_sha256": digest(prepared["inventory"]), "import_manifest": import_manifest,
        "source_manifest_sha256": prepared["source_manifest_sha256"], "selected_extensions": current["selected_extensions"],
        "management_seed": _seed_provenance("agentic-management", prepared["seed"]),
        "overseer_seed": _seed_provenance("overseer", prepared["overseer_seed"])}
    selection = tuple(updated["selected_extensions"])
    try:
        _open_record(paths, updated, selection)
    except Exception as exc:
        raise _invalid_binding(f"Refusing to seal an incomplete offline upgrade binding: {exc}") from exc
    raw = canonical(updated) + b"\n"
    if len(raw) > MAX_RECORD:
        raise DomainError("limit_exceeded", "The upgraded binding exceeds its size bound")
    directory = require_private_directory(paths.instance_root / "config")
    _replace(_write_private_temp(directory, raw), directory / RECORD)
    fsync_directory(directory)
    open_installation(paths, selection)
    return {"schema_version": 1, "binding": str(directory / RECORD), "sha256": digest(raw), "upgrade_commit": commit,
            "packages_updated": updated_packages, "provisioning": provisioned, "grants": current["grants"],
            "state": {"migrated": migrate}, "prior_binding": retained, "recovered_partial_attempt": recovered}
