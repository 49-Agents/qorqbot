"""Initialize one fresh, empty instance from a prepared local installation; never migrates, adopts or starts anything.

Every check precedes the first write. After that a failure leaves the incomplete instance for inspection.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import sys
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from qorqut.bootstrap.history_repository import provision_history_repository
from qorqut.instance_paths import InstancePaths
from qorqut.private_files import DIRECTORY_MODE, require_private_directory, write_private_file
from qorqut.service.instance_arguments import instance_arguments
from qorqut_agentic.behavior.seeds import runtime_text
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal, new_id, utc_now
from qorqut_system import private_files

RECEIPT = "PREPARATION-RECEIPT.json"
MANIFEST = "SOURCE-MANIFEST.json"
MAX_JSON = 4 * 1024 * 1024
# InstancePaths component -> (source component in SOURCE-MANIFEST.json, subdirectory of its destination).
COMPONENT_SOURCES = {"app": ("qorqut-code", "app"), "operations_engine": ("qorqut-operations", ""),
                     "context_engine": ("qorqut-context", ""), "dashboard": ("dashboard", ""),
                     "roles": ("qorqut-agentic", "src/qorqut_agentic/resources/defaults")}
ROLES = ("ordubashy", "session", "learning-applier", "watcher")  # published; sessions are not seeded as agents
ORDUBASHY_PLUGINS = ("email-management",)
AGENTS = (("ordubashy", "ordubashy", "Ordubashy", runtime_text("initial-ordubashy-assignment")),
          ("learning-applier", "learning-applier", "Learning Applier", runtime_text("initial-learning-assignment")))
# ``coordinate_projects`` lets Ordubashy create the first project.
AGENT_CAPABILITIES = {"ordubashy": ["read_global_context", "manage_ecosystem_agents", "coordinate_projects"],
                      "learning-applier": ["read_global_context", "read_agent_experience", "manage_agentic_layer"]}


class InitializationError(Exception):
    """Refused before anything was written."""


class InstanceIncomplete(Exception):
    """Failed after the first write."""


def _inside(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def _read_json(path: Path, label: str):
    """``(value, sha256)``."""
    try:
        with os.fdopen(private_files.open_read(path.parent, path.name), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = stream.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise ValueError
        return json.loads(data), hashlib.sha256(data).hexdigest()
    except (OSError, ValueError) as exc:
        raise InitializationError(f"{label} is missing, unreadable or not a JSON file: {path}") from exc


def _absolute(value, label: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise InitializationError(f"{label} must be an absolute path without traversal")
    return path


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def load_prepared(prepared: Path):
    """``(receipt, {"receipt": sha256, "manifest": sha256}, {component: directory})``."""
    receipt, receipt_digest = _read_json(prepared / RECEIPT, "The preparation receipt")
    from qorqut.source_snapshot import validate_export
    try:
        manifest, manifest_digest = validate_export(prepared / "src")
    except (OSError, ValueError) as exc:
        raise InitializationError(str(exc)) from exc
    if not isinstance(receipt, dict) or receipt.get("format") != 1 or receipt.get("state") != "prepared-not-configured":
        raise InitializationError("The preparation receipt is not a prepared-not-configured receipt (format 1)")
    if (not isinstance(manifest, dict) or manifest.get("format") != 1
            or manifest.get("components") != receipt.get("source_components")):
        raise InitializationError("The source manifest does not match the preparation receipt")
    if receipt.get("source_manifest_sha256") != manifest_digest:
        raise InitializationError(
            "The prepared source manifest digest does not match its receipt; re-export and prepare again")
    sources = {item["name"]: item["destination"] for item in manifest["components"]}
    components, root = {}, prepared / "src"
    for name, (source, subdirectory) in COMPONENT_SOURCES.items():
        if source not in sources:
            raise InitializationError(f"The source manifest has no {source} component")
        location = (root / sources[source] / subdirectory).resolve()
        if not location.is_dir() or not _inside(location, root.resolve()):
            raise InitializationError(f"The prepared {source} source is missing: {location}")
        components[name] = location
    return receipt, {"receipt": receipt_digest, "manifest": manifest_digest}, components


def require_installed(prepared: Path, receipt, factories):
    """This process runs in the prepared environment, and the first-party packages and selected extensions are its
    receipt wheels, imported from inside it."""
    try:
        environment = receipt["environments"]["venv"]
        wheels = {_canonical(entry["name"]): entry for entry in receipt["wheels"]}
        first_party = [_canonical(name) for name in environment["first_party"]]
    except (KeyError, TypeError, AttributeError) as exc:
        raise InitializationError("The preparation receipt records no host environment with its wheels") from exc
    prefix = Path(sys.prefix).resolve()  # prepared/venv: a venv, or a complete Python of a self-contained package
    if prefix != (prepared / "venv").resolve():
        raise InitializationError(
            "The initializer must run in the prepared host environment (prepared/venv), not another interpreter")
    owners, source = metadata.packages_distributions(), (prepared / "src").resolve()
    selected = dict.fromkeys(factory.partition(":")[0].partition(".")[0] for factory in factories)
    for module in ("qorqut", "qorqut_agentic", *selected):
        if not {_canonical(name) for name in owners.get(module, ())} & set(first_party):
            raise InitializationError(
                f"The package {module} is not installed from the prepared environment at its recorded version")
    for name in first_party:
        wheel = wheels.get(name)
        if wheel is None:
            raise InitializationError(f"The first-party distribution {name} is not one of the receipt wheels")
        _require_wheel_origin(prepared, name, wheel)
        for module in sorted(module for module, found in owners.items() if name in map(_canonical, found)):
            _require_location(module, prefix, source)


def _require_location(module, prefix, source):
    outside = f"The package {module} is imported from outside the prepared environment"
    spec = importlib.util.find_spec(module)
    if spec is None:
        locations = []
    elif getattr(spec, "origin", None):
        locations = [spec.origin]
    else:
        locations = list(getattr(spec, "submodule_search_locations", None) or ())
    if not locations:
        raise InitializationError(f"The package {module} cannot be located in the prepared environment")
    for location in locations:
        location = Path(location).resolve()
        if _inside(location, source):
            raise InitializationError(
                f"The package {module} is imported from the source copy, not from its installed wheel")
        if not _inside(location, prefix):
            raise InitializationError(outside)
    loaded = getattr(sys.modules.get(module), "__file__", None)
    if loaded and not _inside(Path(loaded).resolve(), prefix):
        raise InitializationError(f"The package {module} is already imported from outside the prepared environment")


def _require_wheel_origin(prepared: Path, name: str, wheel) -> None:
    """Version, direct-URL origin, wheel file and its SHA-256 of an installed distribution."""
    try:
        distribution = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        raise InitializationError(
            f"The first-party distribution {name} is not installed in the prepared environment") from None
    if distribution.version != wheel["version"]:
        raise InitializationError(
            f"{name} is installed as version {distribution.version}, the receipt wheel is {wheel['version']}")
    parts = Path(wheel["file"]).parts
    if len(parts) != 2 or parts[0] != "wheels":
        raise InitializationError(f"The receipt wheel of {name} is not a file directly under wheels/")
    path, expected = prepared / wheel["file"], wheel["sha256"]
    try:
        actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else None
    except OSError:
        actual = None
    if actual != expected:
        raise InitializationError(
            f"The receipt wheel {wheel['file']} of {name} is missing or no longer has its recorded SHA-256")
    text = distribution.read_text("direct_url.json")
    if text is None:
        raise InitializationError(
            f"{name} has no direct-URL record: it was not installed from the receipt wheel file")
    try:
        origin = json.loads(text)
        url = urlparse(origin["url"])
    except (ValueError, KeyError, TypeError):
        raise InitializationError(f"{name} has an unreadable direct-URL record") from None
    if "vcs_info" in origin or "dir_info" in origin or url.scheme != "file":
        raise InitializationError(
            f"{name} was installed from an editable, VCS or other origin, not from the receipt wheel file")
    recorded = (origin.get("archive_info") or {}).get("hashes", {}).get("sha256")
    installed_from = Path(url2pathname(url.path))
    # A self-contained package records the build machine's copy: the same file name plus pip's SHA-256 is accepted.
    if installed_from.resolve() != path.resolve() and (installed_from.name != path.name or recorded != expected):
        raise InitializationError(
            f"{name} was installed from {unquote(url.path)}, not from the receipt wheel {wheel['file']}")
    if recorded is not None and recorded != expected:
        raise InitializationError(f"{name} records archive SHA-256 {recorded}, the receipt wheel has {expected}")


def check_destination(instance: Path, prepared: Path) -> None:
    if instance == Path(instance.anchor):
        raise InitializationError("The instance root must not be the filesystem root")
    for candidate in (instance, *instance.parents):
        if candidate.is_symlink():
            raise InitializationError(f"The instance root and its ancestors must not be symlinks: {candidate}")
    if not instance.parent.is_dir():
        raise InitializationError("The parent of the instance root must be an existing directory")
    if _inside(instance, prepared) or _inside(prepared, instance):
        raise InitializationError(
            "The instance root must not overlap the prepared output, its source copy or its components")
    if instance.exists() and (not instance.is_dir() or any(instance.iterdir())):
        raise InitializationError(
            "The instance root already exists and is not an empty directory; initialization never resets or resumes")


def owner_context(owner: str) -> InvocationContext:
    from qorqut.agents.models import GLOBAL_CAPABILITIES
    return InvocationContext(Principal(owner, "human"), global_capabilities=GLOBAL_CAPABILITIES, source="dashboard")


def seed_instance(paths: InstancePaths, workspace: Path, selection, owner_name: str) -> dict:
    """Create and seed the store; returns the created identities."""
    from qorqut.agents.internal_create import ensure_agent
    from qorqut.bootstrap.seed import apply_initial_plan, register_context_sources
    from qorqut.composition.assembly import host_assembly, initialize_empty_target
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime

    database = initialize_empty_target(paths, host_assembly(ChangeFeed(), selection), selection)
    runtime = None
    try:
        owner, installation = new_id(), new_id()
        with database.transaction() as uow:
            now = utc_now()
            uow.repository("principals").insert({"id": owner, "kind": "human", "display_name": owner_name})
            uow.repository("installation").insert({"id": "service", "installation_id": installation,
                                                   "owner_principal_id": owner, "created_at": now, "updated_at": now})
        runtime = build_runtime(workspace, paths=paths, database=database, extensions=selection, extension_code=False)
        context, created = owner_context(owner), {}
        with runtime.owned_preparation():
            register_context_sources(database, paths)
            pins, plugin_pins = {}, []
            sources = [("role", name) for name in ROLES] + [("plugin", name) for name in ORDUBASHY_PLUGINS]
            for kind, source in sources:
                with database.read() as uow:
                    plan = runtime.publisher.prepare(
                        context, {"source_id": source}, InvocationOptions(idempotency_key=f"seed-{source}"), uow, kind)
                pin = apply_initial_plan(database, context, plan, runtime.publisher,
                                         runtime.publisher.resolve_file_target, runtime.locks)["artifact"]
                if kind == "role":
                    pins[source] = pin
                else:
                    plugin_pins.append(pin)
            for role, name, display_name, brief in AGENTS:
                created[role] = ensure_agent(
                    runtime, name=name, display_name=display_name, role=pins[role], assignment_brief=brief,
                    plugins=[{**pin, "config": {}} for pin in plugin_pins] if role == "ordubashy" else [],
                    scope={"kind": "ecosystem", "global_capabilities": AGENT_CAPABILITIES[role]})
            result = runtime.application.invoke(
                context, "management_coordinator_set", {"coordinator_id": created["ordubashy"]},
                InvocationOptions(idempotency_key="initialize-coordinator"))
            if result.status != "ok":
                raise DomainError("initialization_failed", f"Selecting the coordinator was refused: {result.error}")
            # The Watcher takes the coordinator's runtime, so it follows the choice.
            from qorqut.watcher.seed import ensure_watcher
            created["watcher"] = ensure_watcher(runtime, context, role_ref=pins["watcher"])
            # Background programs need their definitions registered; only missing system workers are created.
            from qorqut.background.integration import register_programs
            from qorqut.overseer.due import register_program as register_overseer_due
            register_programs(runtime.programs, tables=runtime.domains.tables)
            register_overseer_due(runtime, runtime.programs)
            with database.transaction() as uow:
                runtime.authority.register_workers(uow)
        return {"installation_id": installation, "owner_principal_id": owner, "agents": created,
                "coordinator_id": created["ordubashy"], "role_pins": pins}
    finally:
        if runtime is not None:
            runtime.domains.shared_context.close()
        database.close()


def _make_private(root: Path) -> None:
    """Drop group and other permissions under ``root``; packaged instructions are written 0644."""
    for path in sorted(root.rglob("*")):
        info = private_files.stat_folder(path)
        if not stat.S_ISLNK(info.st_mode) and not private_files.is_private(info):
            private_files.set_private(path, mode=private_files.mode_of(info, mask=0o7777) & ~0o077)


def _write_json(folder, name, value):
    write_private_file(folder, name, json.dumps(value, indent=2, sort_keys=True).encode() + b"\n")


def initialize(prepared_root, instance_root, *, owner_name="Owner", extensions_config=None) -> dict:
    """Returns the written receipt plus ``receipt_file`` and ``service_command``."""
    from qorqut.extensions import installed_selection, validate_entries
    from qorqut.installation import extensions_configuration

    prepared, instance = _absolute(prepared_root, "--prepared-root"), _absolute(instance_root, "--instance-root")
    prepared = prepared.resolve()
    if (not isinstance(owner_name, str) or not owner_name.strip() or len(owner_name) > 120
            or not owner_name.isprintable()):
        raise InitializationError("--owner-name must be 1 to 120 printable characters")
    receipt, digests, components = load_prepared(prepared)
    configuration = ({"extensions": []} if extensions_config is None
                     else extensions_configuration(_absolute(extensions_config, "--extensions-config")))
    factories = [module for module, _, _ in validate_entries(configuration["extensions"])]
    selection = installed_selection(configuration)  # imports only the selected factories
    require_installed(prepared, receipt, factories)
    check_destination(instance, prepared)
    workspace = prepared / "src"
    from qorqut.agentic.installation import initialize_installation, prepare_installation
    agentic_prepared = prepare_installation(workspace, selection.ids)
    paths = InstancePaths(instance, components)  # validates overlaps; writes nothing

    # The first write. The umask keeps the history repository and agent folders owner-only.
    with private_files.private_umask():
        try:
            if not instance.exists():
                os.mkdir(instance, DIRECTORY_MODE)
            private_files.set_private(instance, mode=DIRECTORY_MODE)
            config = require_private_directory(instance / "config", create=True)
            _write_json(config, "extensions.json", configuration)
            write_private_file(config, "owner-token", secrets.token_urlsafe(32).encode())
            agentic = initialize_installation(paths, agentic_prepared)
            created = seed_instance(paths, workspace, selection, owner_name.strip())
            from qorqut.agentic.provisioning import apply as provision_private_roots
            provision_private_roots(paths)
            history = provision_history_repository(paths.operations)  # only here, never at startup
            from qorqut.bootstrap.context_repository import provision_context_repository
            store = provision_context_repository(paths)
            _make_private(instance)
            record = {
                "format": 1, "state": "initialized", "initialized_at": utc_now(), "owner_name": owner_name.strip(),
                **created, "agentic_layer": agentic, "extensions": list(selection.ids),
                "instance_root": str(instance), "workspace": str(workspace),
                "history_repository": {"path": str(history.path), "created": history.created,
                                       "branch": history.branch, "bootstrap_commit": history.commit},
                "context_repository": {"path": str(store.path), "runtime": str(store.runtime),
                                       "created": store.created, "revision": store.revision},
                "components": {name: str(location) for name, location in components.items()},
                "files": {"extensions_config": str(config / "extensions.json"),
                          "token_file": str(config / "owner-token"), "database": str(paths.database)},
                "preparation": {"root": str(prepared), "receipt": str(prepared / RECEIPT),
                                "receipt_sha256": digests["receipt"],
                                "source_manifest_sha256": digests["manifest"],
                                "prepared_at": receipt.get("prepared_at")}}
            _write_json(config, "initialization-receipt.json", record)
        except Exception as exc:
            raise InstanceIncomplete(f"{type(exc).__name__}: {exc}") from exc
    record["receipt_file"] = str(config / "initialization-receipt.json")
    record["service_command"] = service_command(prepared, paths, config)
    return record


def service_command(prepared: Path, paths: InstancePaths, config: Path) -> list[str]:
    """The manual startup command: every path explicit, the token only by file."""
    return [str(prepared / "venv" / "bin" / "python"), "-m", "qorqut.service", "--workspace", str(prepared / "src"),
            *instance_arguments(paths), "--extensions-config", str(config / "extensions.json"),
            "--token-file", str(config / "owner-token")]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Initialize one fresh instance from a prepared local installation (starts nothing).")
    parser.add_argument("--prepared-root", required=True, type=Path, help="the output of tools/prepare-local.py")
    parser.add_argument("--instance-root", required=True, type=Path,
                        help="the new instance directory (absent or empty; its parent exists)")
    parser.add_argument("--owner-name", default="Owner", help="the owner's display name (default: Owner)")
    parser.add_argument("--extensions-config", type=Path,
                        help="JSON object with an extensions list in the trusted factory format")
    args = parser.parse_args(argv)
    try:
        record = initialize(args.prepared_root, args.instance_root, owner_name=args.owner_name,
                            extensions_config=args.extensions_config)
    except InstanceIncomplete as exc:
        print(f"initialize: failed: {exc}. The incomplete instance was left at {args.instance_root} for inspection; "
              "nothing was removed or retried.", file=sys.stderr)
        return 1
    except (InitializationError, DomainError, OSError, ValueError, KeyError) as exc:
        print(f"initialize: refused, nothing was written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    repository = record["history_repository"]
    state = (f"(branch {repository['branch']}, empty bootstrap commit {repository['bootstrap_commit']})"
             if repository["created"] else "(already existed; left untouched)")
    print(f"initialized (nothing started): {record['instance_root']}\n"
          f"owner principal {record['owner_principal_id']}, installation {record['installation_id']}, "
          f"extensions: {', '.join(record['extensions']) or 'none'}\n"
          f"operations repository: {repository['path']} {state}\n"
          f"receipt: {record['receipt_file']}\n"
          "start it manually, when you choose to, with:\n  " + shlex.join(record["service_command"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
