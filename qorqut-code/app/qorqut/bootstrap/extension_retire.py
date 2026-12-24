"""Offline retirement of an optional instruction extension selection.

The instruction layer records the optional extensions an installation selected at its last explicit operation, and no
code path shrinks that selection implicitly. This coordinator is that explicit operation: it proves the instance is not
still using the old add-on, holds instance ownership, prepares the managed update with ``retire_extensions``, applies it
through the same managed path an extension install uses (validate, apply, open check) and prints the result.

``inspect`` is read-only and reports every refusal, the plan summary, and each agent's skill list before and after, so
the deploy can compare them. ``apply`` refuses whenever ``inspect`` would refuse. ``config/installation.json`` is never
checked for refusal; its ``extensions`` entries are printed as information only, and it is used only to name the active
``package-sources`` file.

Nothing here starts the service, contacts a provider or changes an extension that is installed under the extension
contract: retiring ``content`` from the instruction selection leaves an installed contract extension ``content`` alone.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from qorqut_agentic.util import load_yaml
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import PrivateFileError

from qorqut.agentic import managed_plan, managed_update
from qorqut.agentic.installation import OPTIONAL, RETIRED, SOURCES, open_installation
from qorqut.agentic.upgrade import read_binding
from qorqut.bootstrap.legacy_selection import effective_entries
from qorqut.extensions import installed_selection
from qorqut.installation import extensions_configuration
from qorqut.service.instance_arguments import add_instance_arguments, instance_paths_from_arguments
from qorqut.service.ownership import InstanceOwnership

INSTALLATION = "installation.json"
EXTENSIONS = "extensions.json"
MANIFEST = "extension.yaml"
_MAX_SMALL = 1024 * 1024
ATTRIBUTION = {"actor_id": "local-extension-retirement", "actor_kind": "human",
               "reason": "Retire a superseded optional instruction extension"}


def _small(path):
    """Bounded regular-file text read that refuses a link in the exact place of the file."""
    descriptor = None
    try:
        descriptor = private_files.open_read(path.parent, path.name)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SMALL:
            raise OSError("not a bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_SMALL + 1)
    except PrivateFileError as exc:
        raise OSError(str(exc)) from exc   # Windows refuses a link this way; every caller here handles an OSError
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(raw) > _MAX_SMALL:
        raise OSError("file exceeds its size bound")
    return raw.decode("utf-8")


def _json(path):
    value = json.loads(_small(path))
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return value


def _retired_ids(retire):
    if not isinstance(retire, (list, tuple, set)) or not retire:
        raise DomainError("invalid_request", "At least one explicit extension id is required")
    ids = sorted(set(retire))
    if any(not isinstance(item, str) or not item for item in ids):
        raise DomainError("invalid_request", "Extension ids must be non-empty strings")
    return ids


def _add_on(paths, ext_id):
    """Refuse an id the old-style add-on selection still names, read as the service reads it."""
    path = paths.instance_root / "config" / EXTENSIONS
    try:
        configuration = extensions_configuration(path)
        selection = installed_selection({**configuration, "extensions": effective_entries(configuration.get("extensions"))})
    except (DomainError, OSError, ValueError, TypeError, KeyError) as exc:
        return ["The old extension selection " + str(path) + " cannot be read: " + str(exc)]
    if ext_id in selection.ids:
        return [f"The old extension selection still selects {ext_id!r} in " + str(path) + ": remove that entry first"]
    return []


def _folder(paths, ext_id):
    """Refuse files under ``<instance>/extensions/<id>`` unless they are a plain empty folder or a contract extension."""
    folder = paths.installed_extensions / ext_id
    if not os.path.lexists(folder):
        return []
    if os.path.islink(folder) or not os.path.isdir(folder):
        return ["The extension folder " + str(folder) + " is not a plain directory"]
    files, links = [], []
    for root, directories, names in os.walk(folder, followlinks=False):
        for name in sorted(directories):
            candidate = Path(root) / name
            if candidate.is_symlink():
                links.append(candidate)
        for name in sorted(names):
            candidate = Path(root) / name
            if candidate.is_symlink():
                links.append(candidate)
            else:
                files.append(candidate)
    if links:
        return ["The extension folder holds a link, which is refused: " + str(sorted(links)[0])]
    if not files:
        return []
    manifest = folder / MANIFEST
    if manifest.is_file() and not manifest.is_symlink():
        try:
            data = load_yaml(_small(manifest))
        except (OSError, ValueError, TypeError, UnicodeError):
            data = None
        if isinstance(data, dict) and data.get("contract") == 1 and data.get("id") == ext_id:
            # A valid contract extension of this id is the new-style extension: retiring the instruction selection leaves
            # its folder, package, skills and plugin untouched.
            return []
    first = sorted(files)[0]
    return ["The extension folder " + str(folder) + " holds a file that retirement would leave unexplained: "
            + str(first.name if first.parent == folder else first.relative_to(folder))]


def _plugin_ids(ext_id):
    return sorted({binding[1] for binding in OPTIONAL.get(ext_id, {}).get("bindings", ()) if binding[0] == "plugin"})


def _connect(database):
    if not database.is_file() or database.is_symlink():
        return None
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _pins(paths, ext_id):
    """Refuse an id whose plugin a stored agent profile still pins."""
    plugins = set(_plugin_ids(ext_id))
    if not plugins:
        return []
    try:
        connection = _connect(paths.database)
        if connection is None:
            return []
        try:
            rows = connection.execute("SELECT name, profile_json FROM agent_profiles ORDER BY name").fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        return ["The agent profiles cannot be read: " + type(exc).__name__]
    refusals = []
    for row in rows:
        try:
            profile = json.loads(row["profile_json"])
        except (TypeError, ValueError):
            continue
        pinned = sorted(plugins & {grant.get("id") for grant in profile.get("plugins", ())
                                   if isinstance(grant, dict)})
        for plugin in pinned:
            refusals.append(f"The agent profile {row['name']!r} still pins plugin {plugin!r} of {ext_id!r}")
    return refusals


def _folder_parts(paths, export_root, ext_id):
    """The path-part sequences that identify the extension's folders, from the export and the instance."""
    parts = {tuple(Path(SOURCES[source]).parts) for source in OPTIONAL[ext_id]["sources"] if source in SOURCES}
    parts |= {(("extensions", ext_id))}
    for sequence in list(parts):
        parts.add(("extensions",) + sequence)
    try:
        from qorqut.source_snapshot import validate_export
        manifest, _ = validate_export(export_root)
        by_name = {component["name"]: component["destination"] for component in manifest["components"]}
        for source in OPTIONAL[ext_id]["sources"]:
            destination = by_name.get(SOURCES.get(source))
            if destination:
                parts.add(tuple(Path(destination).parts))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return parts


def _inside(entry_path, sequences):
    candidate = Path(entry_path)
    if not candidate.is_absolute():
        return False
    parts = candidate.parts
    for sequence in sequences:
        if not sequence:
            continue
        for start in range(len(parts) - len(sequence) + 1):
            if parts[start:start + len(sequence)] == sequence:
                return True
    return False


def _package_sources(paths, export_root, ext_id):
    """Refuse the active package-sources file naming the extension's plugin or a folder of the extension."""
    installation_path = paths.instance_root / "config" / INSTALLATION
    information = {"installation": str(installation_path), "package_sources": None, "checked": False}
    if not installation_path.is_file():
        return [], information
    try:
        installation = _json(installation_path)
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        return ["The installation configuration " + str(installation_path) + " cannot be read: " + str(exc)], information
    name = installation.get("package_sources")
    information["package_sources"] = name
    if not isinstance(name, str) or not name:
        return [], information
    source_path = Path(name)
    if not source_path.is_absolute():
        return ["The active package-sources path is not absolute: " + str(name)], information
    information["checked"] = True
    if not source_path.is_file() or source_path.is_symlink():
        return ["The active package-sources file is missing: " + str(source_path)], information
    try:
        entries = _json(source_path)
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        return ["The active package-sources file cannot be read: " + str(exc)], information
    plugins = set(_plugin_ids(ext_id))
    sequences = _folder_parts(paths, export_root, ext_id)
    folders = ["instance:" + str(paths.installed_extensions / ext_id)] + ["export:" + "/".join(item) for item in sorted(sequences)]
    information["folders"] = folders
    refusals = []
    for entry_name in sorted(entries):
        entry = entries[entry_name]
        if entry_name in plugins:
            refusals.append(f"The active package sources in {source_path} still name plugin {entry_name!r} of {ext_id!r}")
        if isinstance(entry, dict):
            for key in ("path", "repository"):
                value = entry.get(key)
                if isinstance(value, str) and value and (_inside(value, sequences)
                                                         or Path(value) == paths.installed_extensions / ext_id
                                                         or (paths.installed_extensions / ext_id) in Path(value).parents):
                    refusals.append(f"The active package sources in {source_path} point into {ext_id!r}'s folders: "
                                    + value)
    return refusals, information


def _installation_information(paths):
    """Information only: installation.json extension entries whose class id is a retired instruction id."""
    path = paths.instance_root / "config" / INSTALLATION
    if not path.is_file():
        return []
    try:
        entries = _json(path).get("extensions")
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        return [{"path": str(path), "reason": "unreadable: " + str(exc)}]
    found, seen = [], set()
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("factory"), str):
            continue
        if entry["factory"] in seen:
            continue
        seen.add(entry["factory"])
        try:
            module_name, attribute = entry["factory"].split(":", 1)
            from importlib import import_module
            factory = getattr(import_module(module_name), attribute)
            ext_id = factory(entry.get("config") or {}).id
        except Exception:
            continue
        if ext_id in RETIRED:
            found.append({"path": str(path), "factory": entry["factory"], "id": ext_id,
                          "information": "The old add-on factory still names a retired instruction id; it is not checked."})
    return found


def _profiles(paths):
    try:
        connection = _connect(paths.database)
        if connection is None:
            return []
        try:
            rows = connection.execute("SELECT agent_id, name, profile_json FROM agent_profiles ORDER BY name").fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        return []
    result, seen = [], set()
    for row in rows:
        try:
            profile = json.loads(row["profile_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(profile, dict) or row["agent_id"] in seen:
            continue
        seen.add(row["agent_id"])
        result.append((row["agent_id"], row["name"], profile))
    return result


def _in_effect(paths):
    try:
        connection = _connect(paths.database)
        if connection is None:
            return {}
        try:
            rows = connection.execute("SELECT id, status, in_effect_json FROM extensions").fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        return {}
    result = {}
    for row in rows:
        if row["status"] != "ready":
            continue
        try:
            agents = json.loads(row["in_effect_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(agents, list):
            result[row["id"]] = {value for value in agents if isinstance(value, str)}
    return result


def _extension_skills(paths, ext_id):
    """The skill entries of an installed contract extension's package in the layer, by the package's manifest."""
    manifest = paths.agentic_root / "plugins" / ext_id / "agentic.yaml"
    if not manifest.is_file() or manifest.is_symlink():
        return set()
    try:
        data = load_yaml(_small(manifest))
    except (OSError, ValueError, TypeError, UnicodeError):
        return set()
    entries = data.get("entries") if isinstance(data, dict) else None
    found = set()
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and entry.get("kind") == "skill":
            path = entry.get("path") if isinstance(entry.get("path"), str) else ""
            folder = path.rsplit("/", 1)[0].rsplit("/", 1)[-1] if path.endswith("/SKILL.md") else entry.get("id")
            found.add(f"extension/{ext_id}/{folder}")
    return found


def _instruction_skills(inventory, profile):
    """Skill entries the instruction layer would serve for this profile: those of its pinned role and plugin packages."""
    role = profile.get("role") if isinstance(profile.get("role"), dict) else {}
    pins = {("role", role.get("id")) if isinstance(role.get("id"), str) else None}
    pins |= {("plugin", grant["id"]) for grant in profile.get("plugins", ())
             if isinstance(grant, dict) and isinstance(grant.get("id"), str)}
    pins.discard(None)
    packages = {package["id"]: package for package in inventory.get("packages", ())}
    entries = {package["id"] + "/" + entry["id"]: (package, entry)
               for package in packages.values() for entry in package.get("entries", ())}
    found = set()
    for binding in inventory.get("bindings", ()):
        if (binding.get("kind"), binding.get("native_id")) not in pins:
            continue
        if not binding.get("enabled") or binding.get("template"):
            continue
        for reference in binding.get("entry_refs", ()):
            pair = entries.get(reference)
            if pair is None:
                continue
            package, entry = pair
            if (entry.get("kind") == "skill" and entry.get("native", {}).get("enabled")
                    and package.get("native", {}).get("enabled")):
                found.add(reference)
    return found


def skill_lists(paths, before, after):
    """Each agent's skill list before and after the plan; contract-extension skills are identical in both."""
    effective = _in_effect(paths)
    extension_skills = {}
    for ext_id in effective:
        extension_skills[ext_id] = _extension_skills(paths, ext_id)
    result = []
    for agent_id, name, profile in _profiles(paths):
        shared = set()
        for ext_id, agents in effective.items():
            if agent_id in agents:
                shared |= extension_skills.get(ext_id, set())
        first = sorted(_instruction_skills(before, profile) | shared)
        second = sorted(_instruction_skills(after, profile) | shared)
        result.append({"agent": name, "before": first, "after": second, "identical": first == second})
    return result


def _summary(plan):
    changes = plan.get("changes") or []
    counts = Counter(change["op"] for change in changes)
    target = plan["target_inventory"]
    return {"plan_digest": plan["plan_digest"], "complete": plan["complete"], "conflicts": plan["conflicts"],
            "selected_extensions": plan["selected_extensions"],
            "extension_retire": plan.get("extension_retire"), "extension_install": plan.get("extension_install"),
            "changes": {"total": len(changes), **dict(sorted(counts.items()))},
            "removed_files": sorted(change["path"] for change in changes if change["op"] == "delete"),
            "target_inventory": {"sources": sorted(source["id"] for source in target["sources"]),
                                 "packages": sorted(package["id"] for package in target["packages"]),
                                 "bindings": sorted(binding["kind"] + "/" + binding["native_id"]
                                                    for binding in target["bindings"])}}


def _record_inventory(record):
    inventory = record.get("inventory")
    return inventory if isinstance(inventory, dict) else {}


def preconditions(paths, export_root, ext_id):
    """Every host refusal that does not need the managed plan."""
    refusals = []
    if ext_id not in RETIRED:
        return [f"{ext_id!r} is not a retired instruction extension"]
    refusals += _add_on(paths, ext_id)
    refusals += _folder(paths, ext_id)
    refusals += _pins(paths, ext_id)
    source_refusals, _ = _package_sources(paths, export_root, ext_id)
    refusals += source_refusals
    return refusals


def inspect(paths, export_root, retire):
    """Read-only report: refusals, plan summary and each agent's skill list before and after."""
    ids = _retired_ids(retire)
    report = {"retire": ids, "export": str(Path(export_root)), "refusals": [],
              "installation": _installation_information(paths), "package_sources": {}, "plan": None, "agents": []}
    refusals = []
    for ext_id in ids:
        refusals += preconditions(paths, export_root, ext_id)
        source_refusals, information = _package_sources(paths, export_root, ext_id)
        report["package_sources"][ext_id] = information
    report["refusals"] = refusals
    if refusals:
        return report
    try:
        record, _ = read_binding(paths)
        plan = managed_plan.prepare(paths, export_root, retire_extensions=ids)
    except DomainError as exc:
        report["refusals"] = [exc.message]
        return report
    report["plan"] = _summary(plan)
    report["agents"] = skill_lists(paths, _record_inventory(record), plan["target_inventory"])
    return report


def apply(paths, export_root, retire):
    """Retire the ids in one managed update, after every precondition and the plan's own refusals."""
    ids = _retired_ids(retire)
    refusals = []
    for ext_id in ids:
        refusals += preconditions(paths, export_root, ext_id)
    if refusals:
        raise DomainError("operation_conflict", "Retirement refused: " + "; ".join(refusals),
                          details={"refusals": refusals})
    owner = InstanceOwnership(paths).acquire()
    try:
        owner.verify()
        plan = managed_plan.prepare(paths, export_root, retire_extensions=ids)
        if not plan["complete"] or plan["conflicts"]:
            raise DomainError("import_conflict", "Managed instructions have unresolved conflicts",
                              details={"conflicts": plan["conflicts"]})
        managed_plan.validate_plan(paths, plan)
        result = managed_update.apply(paths, plan, attribution=ATTRIBUTION)
        open_installation(paths, plan["selected_extensions"])
    finally:
        owner.release()
    return {"state": "retired", "retired": ids, "selected_extensions": plan["selected_extensions"],
            "plan_digest": plan["plan_digest"], "changes": _summary(plan)["changes"],
            "worked": result.get("worked"), "replayed": result.get("replayed"),
            "upgrade_commit": result.get("upgrade_commit")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("inspect", "read-only report of refusals, plan summary and per-agent skills"),
                            ("apply", "retire the ids in one managed update")):
        command = commands.add_parser(name, help=help_text)
        add_instance_arguments(command)
        command.add_argument("--export", type=Path, required=True, help="The verified instruction export root")
        command.add_argument("--retire", action="append", required=True, metavar="ID",
                             help="A retired instruction extension id (repeatable)")
    options = parser.parse_args(argv)
    try:
        paths = instance_paths_from_arguments(options, required=())
        if options.command == "inspect":
            report = inspect(paths, options.export, options.retire)
            response = {"ok": not report["refusals"], "result": report}
            status = 0 if not report["refusals"] else 1
        else:
            response = {"ok": True, "result": apply(paths, options.export, options.retire)}
            status = 0
    except DomainError as exc:
        response = {"ok": False, "error": exc.to_dict()}
        status = 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        response = {"ok": False, "error": {"code": "invalid_request", "message": str(exc), "retryable": False}}
        status = 1
    sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
    return status


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DomainError, OSError, ValueError) as error:
        print("Extension retirement refused or interrupted: " + str(error), file=sys.stderr)
        raise SystemExit(1)