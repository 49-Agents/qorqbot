import json
from pathlib import Path
import posixpath

from qorqut import source_snapshot as snapshot

from . import installed_sources
from .installation import CORE, SOURCES
from .inventory import Inventory, _compose_inventory
from .layout_intent import body_of, item_of
from .support import ImportFailure, Source, digest, encoded, is_hex, parents, private_resource, relative

_ROLES = "src/qorqut_agentic/resources/defaults/"
_LIMIT = 96 * 1024 * 1024
_INSTALLED = "installed:"


def _location(source):
    """``(component, folder prefix in it)``; the component of a source from an installed wheel is ``installed:<id>``."""
    source_id, end = source["id"], Path(source.get("root") or "").parts[-3:]
    if source.get("provenance_kind") == "installed_distribution":
        if source_id not in installed_sources.CONNECTORS:
            raise ValueError("Unknown installed source")
        return _INSTALLED + source_id, ""
    # A recorded root tells whether the export already had contract folders, whose package is in code/.
    contract = end == ("extensions", source_id, "code")
    if source_id in ("telegram", "whatsapp") or source_id == "fastmail" and contract:
        return SOURCES["host"], f"extensions/{source_id}/" + ("code/" if contract else "")
    if source_id not in SOURCES:
        raise ValueError("Unexpected standard source")
    return SOURCES[source_id], _ROLES if source_id == "roles" else ""


def _distribution(source):
    return {key: source[key] for key in ("root", "distribution", "version", "distribution_record_sha256", "distribution_files")}


def _recorded_distribution(sources, name):
    """The first source of that id counts, also when a damaged inventory lists it twice."""
    return _distribution(next(source for source in sources if _INSTALLED + source["id"] == name))


def _distribution_observations(distribution):
    """``(records by path, folders)`` that a source witness of the wheel's files would hold."""
    records = {path: {"path": path, "kind": "file", "sha256": sha, "executable": False}
               for path, sha in distribution["distribution_files"].items()}
    return records, sorted({folder for path in records for folder in parents(path)})


def _inputs(standard, seeds):
    """``{component: {path in it: SHA-256}}`` of every file the composition and the seeds read."""
    needed = {}

    def need(component, name, sha, message):
        if needed.setdefault(component, {}).setdefault(name, sha) != sha:
            raise ValueError(message)

    for source in standard["sources"]:
        component, prefix = _location(source)
        needed.setdefault(component, {})
        for path, sha in source["files"].items():
            need(component, prefix + relative(path), sha, "Conflicting source input hashes")
    for key, folder in (("management_seed", "operations/agentic-management/"), ("overseer_seed", "overseer/overseer/")):
        for path, body in seeds[key].items():
            need(SOURCES["roles"], _ROLES + folder + relative(path), digest(body), "Conflicting seed input hashes")
    return needed


class _Bound:
    def __init__(self):
        self.total = 0

    def add(self, size, message):
        self.total += size
        if self.total > _LIMIT:
            raise ValueError(message)


def _size(*values):
    return sum(len(snapshot.canonical(value)) for value in values)


def _installed_reader(name, expected, message):
    source_id = name.removeprefix(_INSTALLED)
    distribution = installed_sources.installed_source(source_id)
    if distribution != expected:
        raise ValueError(message)
    return Source(source_id, distribution["root"], source_id, True, [], installed_distribution=distribution)


def _read_used(reader, needed, bound, message):
    used = {}
    for path, sha in sorted(needed.items()):
        raw = reader.read(path)
        bound.add(len(raw), message)
        if digest(raw) != sha:
            raise ValueError(message)
        used[path] = item_of(raw)
    return used


def capture(root, manifest, standard, seeds):
    """``{component: witness}``: the observed records and folders (or the wheel) and the bytes of the files that were read."""
    needed, bound, result = _inputs(standard, seeds), _Bound(), {}
    components = {component["name"]: component for component in manifest["components"]}
    for name in sorted(needed):
        if name.startswith(_INSTALLED):
            reader = _installed_reader(name, _recorded_distribution(standard["sources"], name),
                                       "Installed distribution changed before witness capture")
            # The wheel's own reading: the recorded one shares its file table with ``standard``.
            distribution = reader.installed_distribution
            used = _read_used(reader, needed[name], bound, "Installed source changed or exceeds capture bound")
            bound.add(_size(distribution), "Installed source witness exceeds capture bound")
            result[name] = {"distribution": distribution, "used_files": used}
            continue
        component = components[name]
        records, directories = snapshot.component_observations(root, component, manifest["components"])
        if digest(snapshot.canonical(records)) != component["snapshot_sha256"]:
            raise ValueError("Source component changed during witness capture")
        bound.add(_size(records, directories), "Source witness exceeds capture bound")
        reader = Source("witness", Path(root) / component["destination"], "witness", True, [], export_component=component, manifest_digest="")
        result[name] = {"records": records, "directories": directories,
                        "used_files": _read_used(reader, needed[name], bound, "Source input changed or exceeds capture bound")}
    return result


def recheck(root, manifest, witnesses):
    """Refuse any change of the captured sources, including folders that hold no recorded file."""
    components = {component["name"]: component for component in manifest["components"]}
    for name, witness in witnesses.items():
        if name.startswith(_INSTALLED):
            reader = _installed_reader(name, witness["distribution"], "Installed distribution RECORD changed during capture")
            if any(digest(reader.read(path)) != item["sha256"] for path, item in witness["used_files"].items()):
                raise ValueError("Installed instruction source changed during capture")
        elif snapshot.component_observations(root, components[name], manifest["components"]) != (witness["records"], witness["directories"]):
            raise ValueError("Source component observations changed during capture")


def _after(previous, path, message):
    """``path``, unless it is unsafe, too long or not after ``previous`` in ascending order."""
    if len(snapshot.relative(path)) > 4096 or path.count("/") >= 64 or path <= previous:
        raise ValueError(message)
    return path


def _within(path, folders):
    return any(path == folder or path.startswith(folder + "/") for folder in folders)


def _check_record(record, excluded):
    if record["kind"] == "file":
        if set(record) != {"path", "kind", "sha256", "executable"} or type(record["executable"]) is not bool or not is_hex(record["sha256"]):
            raise ValueError("Invalid file witness")
        return
    target = record.get("target")
    if set(record) != {"path", "kind", "target"} or not isinstance(target, str):
        raise ValueError("Invalid symlink witness")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(record["path"]), target))
    if not target or "\0" in target or posixpath.isabs(target) or _within(resolved, ["..", *excluded]):
        raise ValueError("Unsafe symlink witness")


def _records(component, components, value, directories):
    """The component's records by path, when records and folders could be a snapshot walk with the component's digest."""
    if not isinstance(value, list) or len(value) > snapshot.MAX_FILES:
        raise ValueError("Invalid component records")
    base = component["destination"] + "/"
    excluded = [row["destination"][len(base):] for row in components if row["destination"].startswith(base)]
    # Each record is judged completely before the next one: the first bad record decides the message.
    paths, path = {}, ""
    for record in value:
        if not isinstance(record, dict) or record.get("kind") not in ("file", "symlink"):
            raise ValueError("Invalid component record")
        path = _after(path, record.get("path"), "Invalid component record ordering")
        if _within(path, excluded) or any(folder.startswith(path + "/") for folder in excluded):
            raise ValueError("Component record crosses ownership")
        if any(folder in paths for folder in parents(path)):
            raise ValueError("Component record crosses a file or symlink")
        _check_record(record, excluded)
        paths[path] = record
    if digest(snapshot.canonical(value)) != component["snapshot_sha256"]:
        raise ValueError("Component witness digest mismatch")
    if not isinstance(directories, list) or len(directories) + len(value) > snapshot.MAX_FILES:
        raise ValueError("Invalid component directories")
    folders, folder = set(), ""
    for entry in directories:
        folder = _after(folder, entry, "Invalid component directory")
        if folder in paths or _within(folder, excluded):
            raise ValueError("Invalid component directory")
        if not folders.issuperset(parents(folder)):
            raise ValueError("Missing or unsafe component directory ancestor")
        folders.add(folder)
    if not all(folders.issuperset(parents(path)) for path in paths):
        raise ValueError("Missing component file ancestor")
    return paths


class _WitnessInventory(Inventory):
    """Resolves instruction aliases as the installed library did when the update was captured.

    An alias counts only when its text is in the witness: the library may have gained or retired aliases since."""

    include_retired_aliases = True
    include_retired_builtin_skills = True

    def supplier(self, source, path):
        supplier, target = super().supplier(source, path)
        return (supplier, target) if supplier is source or supplier.exists(target) else (source, path)

    def alias_paths(self, source_id, root):
        source = self.sources[source_id]
        return tuple(path for path in super().alias_paths(source_id, root) if self.supplier(source, path)[0] is not source)


class _WitnessSource(Source):
    """A source that is read from its witness; no file is opened."""

    def __init__(self, source, component, observed, witness, diagnostics, manifest_sha):
        self.id, self.owner, self.enabled, self.root = source["id"], source["owner"], source["enabled"], Path(source["root"])
        self.diagnostics, self.used, self.classified = diagnostics, {}, set()
        self.export_component, self.manifest_digest = component, manifest_sha
        self.installed_distribution = _distribution(source) if component is None else None
        self.commit, self.repo_prefix, self.clean = (None, None, None) if component is None else (component["commit"], "", None)
        self._prefix, (self._records, self._folders), self._bodies = _location(source)[1], observed, witness["used_files"]

    def exists(self, rel):
        target = self._prefix + relative(rel)
        record = self._records.get(target)
        if record is not None and record["kind"] == "symlink":
            raise ImportFailure("unsafe_path", "Source symlinks are not allowed", path=rel)
        return record is not None or target in self._folders

    def read(self, rel):
        item = self._bodies.get(self._prefix + relative(rel))
        if item is None:
            raise ImportFailure("missing_resource", "Required source input is missing", path=rel)
        body = body_of(item)
        self.used[rel] = digest(body)
        self.classified.add(rel)
        return body

    def tree(self, rel, *, root_resources=False):
        if rel:
            relative(rel)
        elif not root_resources:
            raise ImportFailure("unsafe_path", "Empty source tree")
        root = self._prefix + (rel and rel + "/")
        if root and root.rstrip("/") not in self._folders:
            raise ImportFailure("missing_resource", "Source directory is missing", path=rel)
        found = []
        for path, record in self._records.items():
            if not path.startswith(root) or root_resources and any(map(private_resource, path[len(root):].split("/"))):
                continue
            if record["kind"] != "file":
                raise ImportFailure("unsafe_path", "Source assets must be ordinary files", path=path)
            found.append(path[len(self._prefix):])
        return sorted(found)


def _observed(name, witness, sources, components, needed, bound):
    """``(records by path, folders)`` of one witness whose used files are exactly the needed ones."""
    if name.startswith(_INSTALLED):
        if (not isinstance(witness, dict) or set(witness) != {"distribution", "used_files"}
                or witness["distribution"] != _recorded_distribution(sources, name)):
            raise ValueError("Invalid installed distribution witness")
        records, folders = _distribution_observations(witness["distribution"])
        folders, size = set(folders), _size(witness["distribution"])
    else:
        if not isinstance(witness, dict) or set(witness) != {"records", "directories", "used_files"}:
            raise ValueError("Invalid source witness")
        records = _records(components[name], components.values(), witness["records"], witness["directories"])
        folders, size = set(witness["directories"]), _size(witness["records"], witness["directories"])
    used = witness["used_files"]
    if not isinstance(used, dict) or set(used) != set(needed):
        raise ValueError("Source witness input set differs")
    for path, item in used.items():
        if not isinstance(item, dict) or set(item) != {"sha256", "content_base64"}:
            raise ValueError("Invalid source witness input")
        raw, record = body_of(item), records.get(path)
        size += len(raw)
        if (record is None or record["kind"] != "file" or encoded(raw) != item["content_base64"]
                or not digest(raw) == item["sha256"] == needed[path] == record["sha256"]):
            raise ValueError("Source input does not match component witness")
    bound.add(size, "Source witness exceeds capture bound")
    return records, folders


def _replayed(root, source, component, prefix, folders, manifest_sha, selected):
    """Refuse a source whose record differs from what an import of this component would record."""
    source_id = source["id"]
    # The content-library id stays for every binding or retained intent that recorded it.
    owner = {"email": "email-management", "content-library": "content"}.get(source_id, source_id)
    same = source["owner"] == owner and source["enabled"] is (source_id in ("host", "roles") or owner in selected)
    if component is None:
        if not same:
            raise ValueError("Installed source ownership differs")
        return
    if prefix and prefix.rstrip("/") not in folders:
        raise ValueError("Missing witnessed source root")
    if (not same or source["root"] != str(Path(root) / component["destination"] / prefix) or source["source_manifest_sha256"] != manifest_sha
            or any(source[key] != component[key] for key in ("commit", "tree", "snapshot_sha256"))):
        raise ValueError("Standard source provenance differs from component")


def validate(root, manifest_raw, standard, seeds, witnesses, selected):
    """Compose the inventory again from the witnesses and require ``standard``; gives the manifest."""
    manifest = snapshot.validate_manifest(json.loads(manifest_raw, object_pairs_hook=snapshot.unique_object))
    manifest_sha, components = digest(manifest_raw), {component["name"]: component for component in manifest["components"]}
    needed, sources, packages = _inputs(standard, seeds), standard["sources"], standard["packages"]
    if not isinstance(witnesses, dict) or set(witnesses) != set(needed):
        raise ValueError("Source witness component set differs")
    bound = _Bound()
    observed = {name: _observed(name, witnesses[name], sources, components, needed[name], bound) for name in sorted(needed)}
    # Retained updates may come from before the instructions moved, the host package's new name and the terminal plugin's retirement.
    old_host = any(source["id"] == "host" and "app/bazarlyk/agentic/assets/index.json" in source["files"] for source in sources)
    inventory = _WitnessInventory(relocated_instructions=any(package["id"] == "runtime-instructions" for package in packages),
                                  host_package="bazarlyk" if old_host else "qorqut")
    selected = {*selected, *CORE}
    if any(package["id"] == "imported-terminal-control" and package["native"]["enabled"] for package in packages):
        selected.add("agent-terminal-control")
    for source in sources:
        name, prefix = _location(source)
        component = components.get(name)
        _replayed(root, source, component, prefix, observed[name][1], manifest_sha, selected)
        inventory.sources[source["id"]] = _WitnessSource(source, component, observed[name], witnesses[name], inventory.diagnostics, manifest_sha)
    if _compose_inventory(inventory, selected, (), None) != standard:
        raise ValueError("Standard inventory differs from witnessed inputs")
    return manifest
