from contextlib import contextmanager
from copy import deepcopy
from importlib import metadata, resources
import json
from pathlib import Path

from qorqut.private_files import fsync_directory, read_private_file, require_private_directory, write_private_file
from qorqut.source_snapshot import unique_object, validate_export
from qorqut_agentic import AgenticLayer
from qorqut_agentic.store import Store
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from . import installed_sources as wheels
from .inventory import inventory_sources
from .plans import _validate_manifest, build_import_plan, import_manifest
from .support import (ImportFailure, Source, canonical, crosses_link, decoded, digest, git_executable, is_hex, is_instance_id,
                      relative, without)
from .view import HostAgenticView

RECORD = "agentic-layer.json"
MAX_RECORD = 96 * 1024 * 1024
IDENTITY = {"name": "Qorqut", "email": "qorqut@localhost"}
CORE = {"email-management"}
# Retired ids can never be selected anew, but recorded bindings name them: keep their rows in SOURCES and OPTIONAL.
RETIRED = frozenset({"content", "paper"})
SOURCES = {"host": "qorqut-code", "roles": "qorqut-agentic", "email": "email-management", "content": "qorqut-content",
           "content-library": "content-library", "paper": "qorqut-paper", "fastmail": "qorqut-fastmail"}
OPTIONAL = {
    owner: {"sources": {owner}, "packages": {"imported-" + package}, "bindings": {("extension", owner)}}
    for owner, package in (("telegram", "telegram"), ("whatsapp", "whatsapp"), ("content", "content"),
                           ("paper", "paper-metadata"), ("fastmail", "fastmail-metadata"))}
OPTIONAL["content"]["sources"].add("content-library")
OPTIONAL["content"]["bindings"].add(("plugin", "content-creation"))
# Stored bindings are held to this set for ever; a role added later is required of a new binding only.
STORED_REQUIRED_ROLES = frozenset({"ordubashy", "learning-applier"})
REQUIRED_ROLES = STORED_REQUIRED_ROLES | {"watcher", "session"}
# Seeded package: (its folder in the qorqut_agentic package, the files it must have).
SEEDS = {
    "user-preferences": ("resources/defaults/user-preferences", ("agentic.yaml", "SKILL.md")),
    "agentic-management": ("resources/defaults/operations/agentic-management", ("agentic.yaml", "bootstrap.md", "skills/manage/SKILL.md")),
    "overseer": ("resources/defaults/overseer/overseer", ("agentic.yaml", *(f"{folder}/{name}{suffix}" for folder, suffix in (
        ("instructions", ".md"), ("workflows", ".yaml")) for name in ("extract", "review", "apply"))))}
OVERSEER_REFS = ("overseer/extract-instructions", "overseer/review-instructions", "overseer/apply-instructions",
                 "overseer/record-direct-instruction", "overseer/extract", "overseer/review", "overseer/apply")
# What every catalogue must hold: {ref: (kind, path below the root or None for any)}.
REQUIRED_REFS = {
    "agentic-management/bootstrap": ("instruction", None), "agentic-management/manage": ("skill", None),
    "user-preferences/preferences": ("skill", "user-preferences/SKILL.md"),
    **{ref: ("workflow" if ref.endswith(("/extract", "/review", "/apply")) else "instruction", None) for ref in OVERSEER_REFS}}
_BINDING_KEYS = {"version", "instance_id", "root", "state", "inventory", "inventory_sha256", "import_manifest",
                 "source_manifest_sha256", "selected_extensions", "initial_commit", "management_seed", "overseer_seed", "preferences_seed"}


class _RecoveryPending(ValueError):
    pass


class RecoveryPendingError(DomainError):
    """An interrupted change must be finished first; the message names the command that does it."""


def _failure(message, *, details=None):
    return DomainError("agentic_installation_invalid",
                       message + "; an existing installation requires an explicit offline upgrade", details=details)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _seed_version():
    return metadata.version("qorqut-agentic")


def _seed_folder(package):
    """The package's folder below the defaults of an export and below an authoring root."""
    return SEEDS[package][0].removeprefix("resources/defaults/")


def seed_files(package="agentic-management"):
    """The files of the seed in the installed ``qorqut_agentic``, by path in its folder."""
    folder, required = SEEDS[package]
    found, pending = {}, [("", resources.files("qorqut_agentic").joinpath(folder))]
    while pending:
        path, node = pending.pop()
        if node.is_dir():
            pending += [(f"{path}/{child.name}".lstrip("/"), child) for child in node.iterdir()]
        elif not node.is_file():
            raise _failure(f"Invalid packaged {package} resource")
        else:
            found[path] = node.read_bytes()
            if len(found[path]) > 1024 * 1024:
                raise _failure(f"Oversized packaged {package} resource")
    if not {"agentic.yaml", *required} <= found.keys():
        raise _failure(f"Missing packaged {package} manifest or required entries")
    return dict(sorted(found.items()))


def _seed_provenance(package, seed):
    return {"distribution": "qorqut-agentic", "version": _seed_version(),
            "resource": "qorqut_agentic/" + SEEDS[package][0],
            "files": {path: digest(body) for path, body in sorted(seed.items())}}


def connector_root(component, connector):
    """The connector's package folder in an export's code component; exports before the contract folders have no ``code/``."""
    folder = component / "extensions" / connector
    return folder / "code" if connector in wheels.CONNECTORS and (folder / "code").is_dir() else folder


def prepare_installation(export_root, selected_extensions, *, _historical=False):
    """Read-only preflight of a verified export. ``_historical`` accepts the retired ids a recorded binding named."""
    selected = sorted(set(selected_extensions))
    retired = sorted(RETIRED.intersection(selected))
    if retired and not _historical:
        raise _failure("Retired extension selection cannot be newly selected: " + ", ".join(retired))
    try:
        manifest, manifest_digest = validate_export(export_root)
        components = {component["name"]: component for component in manifest["components"]}
        if "qorqut-agentic" not in components:
            raise _failure("Missing qorqut-agentic source component")
        roots = {key: Path(export_root) / components[name]["destination"] / (
            "src/qorqut_agentic/resources/defaults" if key == "roles" else "") for key, name in SOURCES.items() if name in components}
        missing = sorted({SOURCES[source] for owner in retired for source in OPTIONAL[owner]["sources"] if source not in roots})
        if missing:
            raise _failure(f"The export lacks selected extension sources: {missing!r}",
                           details={"missing_components": missing, "selected_extensions": selected})
        installed = []
        for connector in ("telegram", "whatsapp", "fastmail"):
            if connector not in selected:
                continue
            if connector not in roots and "qorqut-code" in components:
                roots[connector] = connector_root(roots["host"], connector)
            if connector not in roots or not roots[connector].is_dir():
                try:
                    roots[connector] = wheels.installed_source(connector)["root"]
                except ImportFailure as exc:
                    raise _failure(f"No usable source for selected connector {connector}: {exc}", details={
                        "missing_components": ["qorqut-" + connector], "selected_extensions": selected}) from exc
                installed.append(connector)
        roots = {key: str(root) for key, root in roots.items()}
        inventory = inventory_sources(roots, sorted(CORE | OPTIONAL.keys() & set(selected)), export_root=export_root,
                                      installed_sources=installed)
        if inventory["coverage"]["complete"] is not True:
            raise _failure("Incomplete agentic source inventory: " + json.dumps(inventory["diagnostics"]))
        HostAgenticView(None, inventory)
        _verify_inventory(inventory, selected, manifest_digest, required_roles=REQUIRED_ROLES)
        enabled = {package["id"] for package in inventory["packages"] if package["native"]["enabled"]}
        for package_id in ("runtime-instructions", "tool-instructions"):
            if package_id not in enabled:
                raise _failure("Missing required instruction package: " + package_id)
        plan = build_import_plan(inventory)
        source = Source("roles", roots["roles"], "roles", True, [], export_component=components["qorqut-agentic"],
                        manifest_digest=manifest_digest)
        seeds = {}
        for package, label in (("agentic-management", "agentic-management"), ("overseer", "overseer"),
                               ("user-preferences", "user preferences")):
            folder, required = _seed_folder(package), SEEDS[package][1]
            seeds[package] = {path.removeprefix(folder + "/"): source.read(path) for path in source.tree(folder)}
            if not set(required) <= seeds[package].keys():
                raise _failure(f"Missing required {label} defaults")
        git = git_executable()
        if git is None:
            raise _failure("Git is required for agentic initialization")
        return {"inventory": inventory, "plan": plan, "seed": seeds["agentic-management"], "overseer_seed": seeds["overseer"],
                "git": git, "preferences_seed": seeds["user-preferences"], "selected_extensions": selected,
                "source_manifest_sha256": manifest_digest, "export_root": str(Path(export_root))}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _failure(str(exc)) from exc


def _read_required_entries(layer):
    for ref in ("agentic-management/bootstrap", "agentic-management/manage", "user-preferences/preferences", *OVERSEER_REFS):
        layer.catalog.read_entry(ref)


def initialize_installation(paths, prepared):
    """Create the layer, commit the imported and seeded files, and seal the binding record last."""
    # Read the export again: a caller could have changed the prepared plan or bytes.
    if prepare_installation(prepared["export_root"], prepared["selected_extensions"]) != prepared:
        raise _failure("Prepared sources or installation plan changed after preflight")
    for target in (paths.agentic_root, paths.agentic_runtime):
        if crosses_link(target):
            raise _failure("Fresh agentic paths cannot traverse symlinks")
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise _failure("Fresh agentic target must be absent or empty")
    plan = prepared["plan"]
    if (plan.get("plan_digest") != digest(without(plan, "plan_digest")) or plan.get("conflicts")
            or not plan.get("coverage", {}).get("complete") or any(change.get("op") != "create" for change in plan["changes"])):
        raise _failure("Fresh import plan is invalid")
    files = {change["path"]: decoded(change["content_base64"]) for change in plan["changes"]}
    if {path: digest(body) for path, body in files.items()} != plan["desired_files"]:
        raise _failure("Fresh import bytes do not match the plan")
    seeds = {}
    for package, key, name in (("agentic-management", "management_seed", "seed"), ("overseer", "overseer_seed", "overseer_seed"),
                               ("user-preferences", "preferences_seed", "preferences_seed")):
        seeds[key] = _seed_provenance(package, prepared[name])
        for path, body in prepared[name].items():
            target = f"{_seed_folder(package)}/{relative(path)}"
            if target in files:
                raise _failure("Fresh defaults conflict with imported content")
            files[target] = body
    layer = AgenticLayer.initialize(paths.agentic_root, paths.agentic_runtime, git_executable=prepared["git"],
                                    git_user=IDENTITY, attribution_source="host_installer")
    tree = layer._ctx.tree  # The public authoring interface refuses the protected areas.
    for path, body in sorted(files.items()):
        if tree.kind(path) != "missing":
            raise _failure("Fresh installation destination already exists")
        tree.write_atomic(path, body)
    layer.changes.scan({"actor_id": "system:installer", "actor_kind": "system",
                        "reason": "Initialize agentic procedures from verified prepared sources",
                        "source_refs": ["source-manifest:sha256:" + prepared["source_manifest_sha256"]]})
    if not layer.catalog.validate()["valid"] or layer.recovery_required:
        raise _failure("Initialized agentic catalog is invalid")
    _read_required_entries(layer)
    git = layer.history.git
    git.run(["add", "-A", "--", *sorted(files)])
    git.run(["commit", "--no-verify", "--no-gpg-sign", "-q", "-m", "Initialize imported procedures and agentic management guidance"])
    commit = layer.history._head()
    layer.changes.link_commit(commit, {path: digest(body) for path, body in files.items()})
    inventory = prepared["inventory"]
    raw = canonical({
        "version": 2, "instance_id": layer.instance_id, "root": str(paths.agentic_root), "state": str(paths.agentic_runtime),
        "inventory": inventory, "inventory_sha256": digest(inventory), "import_manifest": import_manifest(plan),
        "source_manifest_sha256": prepared["source_manifest_sha256"], "selected_extensions": prepared["selected_extensions"],
        "initial_commit": commit, **seeds}) + b"\n"
    if len(raw) > MAX_RECORD:
        raise _failure("Agentic binding exceeds its size bound")
    directory = require_private_directory(paths.instance_root / "config", create=True)
    # A link publishes the complete bytes and never replaces an existing binding.
    temporary = write_private_file(directory, ".agentic-layer.pending", raw)
    private_files.link_entry(directory, temporary.name, RECORD)
    private_files.remove_entry(directory, temporary.name)
    fsync_directory(directory)
    return {"path": str(directory / RECORD), "sha256": digest(raw), "instance_id": layer.instance_id, "initial_commit": commit}


def _verify_provenance(source, manifest_digest):
    source_id, commit, clean = source["id"], source.get("commit"), source.get("clean")
    if source_id.startswith("custom-") or source_id == "email-guidance":  # These may be unversioned folders.
        _require((commit is None or is_hex(commit, 40)) and clean in (None, True), "Invalid explicit custom-source provenance")
    elif source.get("provenance_kind") == "installed_distribution":
        recorded, version = source.get("distribution_files"), source.get("version")
        _require(source_id in wheels.CONNECTORS and source.get("distribution") == "qorqut-" + source_id
                 and commit is None and clean is None and isinstance(version, str) and version
                 and is_hex(source.get("distribution_record_sha256")) and isinstance(recorded, dict)
                 and all(recorded.get(path) == sha for path, sha in source["files"].items()), "Invalid installed-distribution provenance")
    else:
        _require(source.get("provenance_kind") == "committed_export" and "clean" in source and clean is None,
                 "Installed source lacks committed-export provenance")
        _require(is_hex(commit, 40) and is_hex(source.get("tree"), 40) and is_hex(source.get("snapshot_sha256"))
                 and is_hex(source.get("source_manifest_sha256")), "Malformed exported-source provenance")
        _require(source["source_manifest_sha256"] == manifest_digest, "Source manifest digest mismatch")
    _require(source["snapshot_digest"] == digest(source["files"]), "Source provenance digest mismatch")
    for path, sha in source["files"].items():
        relative(path)
        _require(is_hex(sha), "Invalid used-file provenance")


def _verify_inventory(inventory, selected, manifest_digest, *, required_roles=STORED_REQUIRED_ROLES):
    required = {"host", "roles", "email"}.union(*(OPTIONAL[owner]["sources"] for owner in OPTIONAL.keys() & set(selected)))
    coverage = inventory["coverage"]
    _require(required <= {source["id"] for source in inventory["sources"]}
             and coverage["asset_count"] == len(inventory["assets"]) and coverage["package_count"] == len(inventory["packages"]),
             "Incomplete inventory source or coverage records")
    for source in inventory["sources"]:
        _verify_provenance(source, manifest_digest)
    enabled = {package["id"] for package in inventory["packages"] if package["native"]["enabled"]}
    _require({"imported-host-builtins", "imported-roles", "imported-email-management"} <= enabled,
             "Missing required active core packages")
    _verify_roles(inventory, required_roles)


def _verify_roles(inventory, required_roles):
    bound = {binding["native_id"] for binding in inventory["bindings"] if binding["kind"] == "role" and binding["enabled"]}
    _require(set(required_roles) <= bound, "Missing required role bindings")


def _verify_seed(seed, package, required, *, exact_version):
    """``exact_version`` None accepts the version of any earlier distribution."""
    _require(isinstance(seed, dict) and set(seed) == {"distribution", "version", "resource", "files"}
             and seed["distribution"] == "qorqut-agentic" and isinstance(seed["version"], str) and seed["version"].strip()
             and exact_version in (None, seed["version"]) and seed["resource"] == "qorqut_agentic/" + SEEDS[package][0]
             and isinstance(seed["files"], dict) and set(required) <= seed["files"].keys() and all(map(is_hex, seed["files"].values())),
             f"Malformed {package} seed provenance")
    for path in seed["files"]:
        relative(path)


def current_seed_files(paths, package):
    """The installed files of a seeded package by path in it; links are left out."""
    root = paths.agentic_root / _seed_folder(package)
    if not root.is_dir() or crosses_link(root):
        return {}
    return {relative(path.relative_to(root).as_posix()): path.read_bytes() for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink()}


def _active_inventory(layer, inventory, selected):
    """A copy of the inventory whose optional sources are enabled exactly as ``selected`` (a set) says."""
    packages, sources = ({row["id"]: row for row in inventory[name]} for name in ("packages", "sources"))
    bindings = {(row["kind"], row["native_id"]): row for row in inventory["bindings"]}
    for owner in selected & OPTIONAL.keys():
        expected = OPTIONAL[owner]
        _require(expected["sources"] <= sources.keys() and expected["packages"] <= packages.keys()
                 and expected["bindings"] <= bindings.keys(),
                 f"Selected {owner} procedures were not imported; an offline import/update is required")
        rows = [bindings[key] for key in expected["bindings"]]
        _require(all(sources[key]["owner"] == owner for key in expected["sources"])
                 and all(packages[key]["native"]["owner"] == owner for key in expected["packages"])
                 and all(row["owner"] == owner and not row["template"] and row["source_id"] in expected["sources"]
                         and row["package_id"] in expected["packages"] for row in rows),
                 "Invalid imported binding for selected " + owner)
        report = layer.catalog.validate(package_ids=sorted(expected["packages"]))
        _require(report["valid"] and expected["packages"] <= {package["id"] for package in report["packages"]},
                 f"Selected {owner} authored packages are missing or invalid; an offline update is required")
    active = deepcopy(inventory)
    owners = {source: owner for owner, spec in OPTIONAL.items() for source in spec["sources"]}
    templates = {row["package_id"] for name in ("assets", "bindings") for row in inventory[name] if row["template"]}
    # Optional package -> whether it is active now.
    optional = {key: package["native"]["owner"] in selected and key not in templates
                for key, package in packages.items() if package["native"]["owner"] in OPTIONAL}
    for source in active["sources"]:
        if source["id"] in owners:
            source["enabled"] = owners[source["id"]] in selected
    for package in active["packages"]:
        if package["id"] in optional:
            enabled = package["native"]["enabled"] = optional[package["id"]]
            for entry in package["entries"]:
                entry["native"]["enabled"] = enabled and not entry["native"].get("template") and entry["kind"] != "template"
    for asset in active["assets"]:
        if asset["package_id"] in optional:
            asset["enabled"] = optional[asset["package_id"]] and not asset["template"]
    for binding in active["bindings"]:
        if binding["source_id"] in owners:
            binding["enabled"] = (owners[binding["source_id"]] in selected and not binding["template"]
                                  and binding["package_id"] not in templates)
    active["source_digest"] = digest(active["sources"])
    return active


def _validate_binding(paths, record, *, _verified_candidate=None, _historical=False):
    """Everything about a binding record that can be checked without opening the layer.

    ``_verified_candidate`` is the record already derived again from the retained layout evidence."""
    _require(isinstance(record, dict) and type(record["version"]) is int and record["version"] == 2
             and set(record) - {"layout_upgrade"} == _BINDING_KEYS,
             "Unsupported host<->module binding or legacy layout; an explicit offline upgrade is required")
    _require((record["root"], record["state"]) == (str(paths.agentic_root), str(paths.agentic_runtime)),
             "Agentic binding paths differ from InstancePaths")
    selected, inventory, imported = record["selected_extensions"], record["inventory"], record["import_manifest"]
    _require(isinstance(selected, list) and all(isinstance(value, str) and value for value in selected)
             and selected == sorted(set(selected)), "Malformed initial trusted extension selection")
    _require(is_instance_id(record["instance_id"]), "Malformed module identity")
    _require(is_hex(record["inventory_sha256"]) and is_hex(record["source_manifest_sha256"]) and is_hex(record["initial_commit"], 40),
             "Malformed binding digest or commit")
    _require(record["inventory_sha256"] == digest(inventory), "Inventory digest mismatch")
    _verify_inventory(inventory, selected, record["source_manifest_sha256"])
    _validate_manifest(imported)
    _require(imported["bindings"] == inventory["bindings"], "Import manifest does not preserve the complete inventory")
    _require(imported["source_digest"] == inventory["source_digest"], "Import manifest differs from the bound inventory")
    if "layout_upgrade" in record:
        _verify_migrated(paths, record, _verified_candidate)
        return record  # Its evidence covers the files and seeds checked below.
    _require(imported["files"] == build_import_plan(inventory)["desired_files"],
             "Import manifest does not preserve the complete inventory")
    version = None if _historical else _seed_version()
    # Only the first files of SEEDS are required here: older Overseer seeds lack the others.
    for key, package, needed in (("management_seed", "agentic-management", 3), ("overseer_seed", "overseer", 2),
                                 ("preferences_seed", "user-preferences", 2)):
        _verify_seed(record[key], package, SEEDS[package][1][:needed], exact_version=version)
    return record


def _verify_migrated(paths, record, candidate):
    from .layout_binding import build_candidate
    from .layout_intent import _read_intent
    from .upgrade import history_directory

    move = record["layout_upgrade"]
    _require(isinstance(move, dict) and set(move) == {
        "format_version", "plan_digest", "prior_binding_sha256", "intent_sha256", "git_receipt_sha256", "resulting_commit",
        "preference_origin"} and type(move["format_version"]) is int and move["format_version"] == 1, "Malformed layout upgrade metadata")
    _require(is_hex(move["plan_digest"]), "Malformed layout plan digest")
    if candidate is None:
        intent = _read_intent(history_directory(paths) / f"layout-{move['plan_digest']}.json")
        candidate = build_candidate(paths, intent["plan"])[0]
    _require(record == candidate, "Migrated binding differs from retained evidence")


@contextmanager
def _validated_installed_binding(paths, *, timeout, offline_read_only=False):
    """The installed binding record, verified with its retained history while the shared authoring lock is held."""
    from . import managed_journal
    from .layout_activation import incomplete, validate_completed
    from .layout_intent import _retained_reads, retained_intents

    with Store(paths.agentic_runtime).lock(exclusive=False, timeout=timeout), _retained_reads():
        raw = read_private_file(paths.instance_root / "config" / RECORD, max_bytes=MAX_RECORD)
        record = json.loads(raw, object_pairs_hook=unique_object)
        updates = managed_journal.discover(paths)
        _require(all("journal" in found and managed_journal.read(found["journal"])["phase"] == "complete" for found in updates.values()),
                 "Unfinished managed update; explicit offline resume is required")
        intents, verified = retained_intents(paths), {}
        _require(not incomplete(paths, intents, _verified=verified, offline_read_only=offline_read_only),
                 "Unfinished layout upgrade; explicit offline resume is required")
        if updates or "managed_upgrade" in record:
            from .managed_ancestry import verify
            verify(paths, record, raw, layout_intents=intents, layout_verified=verified, offline_read_only=offline_read_only)
        else:
            candidate = validate_completed(paths, record, _intents=intents, _verified=verified, offline_read_only=offline_read_only)
            _validate_binding(paths, record, _verified_candidate=candidate)
        yield record


def open_installation(paths, selected_extensions):
    """``(layer, view)`` of the installation, opened without a write; ``selected_extensions`` is the current trusted choice."""
    try:
        with _validated_installed_binding(paths, timeout=10) as record:
            return _open_validated_record(paths, record, selected_extensions)
    except _RecoveryPending as exc:
        from .recovery_command import recovery_command
        raise RecoveryPendingError(
            "agentic_installation_invalid",
            "Qorqbot cannot start: an interrupted change must be finished first. No data needs to be repaired by hand. "
            f"Make sure that Qorqbot is stopped, then run:\n{recovery_command(paths)}\nAfter that, start Qorqbot again. "
            "If this command has already failed, do what its message says. If the message does not tell you to run it again, "
            "save it and ask for help.") from exc
    except Exception as exc:
        raise _failure(f"Cannot open installed agentic layer: {exc}") from exc


def _open_record(paths, record, selected_extensions, *, _verified_candidate=None):
    """Validate and open a record that is not published yet."""
    _validate_binding(paths, record, _verified_candidate=_verified_candidate)
    return _open_validated_record(paths, record, selected_extensions)


def _open_validated_record(paths, record, selected_extensions):
    layer = AgenticLayer.open(paths.agentic_root, paths.agentic_runtime, attribution_source="host_authenticated")
    return _validate_open_layer(paths, record, selected_extensions, layer)


def _validate_open_layer(paths, record, selected_extensions, layer):
    git = paths.agentic_root / ".git"
    _require(git.is_dir() and not git.is_symlink(), "The initialized agentic Git repository is missing or not a local directory")
    _require(layer.instance_id == record["instance_id"], "Wrong agentic module instance")
    _require(layer.history.status()["head"], "The initialized agentic Git repository has no usable HEAD commit")
    invalid = "Agentic state requires recovery or catalog correction"
    if layer.recovery_required:
        raise _RecoveryPending(invalid)
    _require(layer.catalog.validate()["valid"], invalid)
    _read_required_entries(layer)
    HostAgenticView(layer, record["inventory"])
    return layer, HostAgenticView(layer, _active_inventory(layer, record["inventory"], set(selected_extensions)))
