from __future__ import annotations

import base64
from contextlib import contextmanager
from copy import deepcopy
import json
import posixpath

from qorqut import extension_package
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.catalog.packages import extension_skill
from qorqut_agentic.behavior import sources as instruction_sources
from qorqut_agentic.behavior.instructions import Instructions, from_catalog
from qorqut_agentic.behavior.tool_help import ToolInstructions
from qorqut_agentic.errors import AgenticError
from qorqut_operations.contracts import DomainError

from .inventory import is_preferences, package_path, same_entries
from .support import MAX_FILE_BYTES, decoded, digest, identifier, relative, read_yaml

CONSISTENCY_ATTEMPTS = 3
OVERSEER_ROLE = LEARNING_APPLIER_ROLE


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _agent_id(profile):
    return _field(profile, "agent_id")


def _role_id(profile):
    return _field(_field(profile, "role"), "id")


def _invalid(message):
    raise DomainError("invalid_agentic_inventory", message)


def _require(condition, message):
    if not condition:
        _invalid(message)


def conflict(message="Managed instructions changed during projection; retry"):
    return DomainError("agentic_revision_conflict", message, retryable=True)


def _unavailable(kind, message):
    return DomainError(f"agentic_{kind}_unavailable", message)


def _bytes(resource):
    if resource["encoding"] == "utf-8":
        body = resource["content"].encode("utf-8")
    elif resource["encoding"] == "base64":
        body = base64.b64decode(resource["content"], validate=True)
    else:
        raise DomainError("invalid_agentic_resource", "Unsupported managed resource encoding")
    if digest(body) != resource["sha256"]:
        raise conflict("Managed resource changed during reading")
    return body


def _bools(value, *keys):
    return all(type(value[key]) is bool for key in keys)


def _alias_target(alias):
    source_id, path = alias.get("source_id"), alias.get("path", "")
    if source_id == "host" and path.startswith("app/bazarlyk/"):
        target = instruction_sources.location("host", path.replace("app/bazarlyk/", "app/qorqut/", 1))
        return target and target.replace("app/qorqut/", "app/bazarlyk/", 1)
    return instruction_sources.location(source_id, path)


class HostAgenticView:
    """Reads the current authored files, but takes every activation and binding from the verified inventory alone."""

    extensions = None  # The registry of installed extensions, set by the runtime composition.

    def __init__(self, layer, inventory):
        self._layer = layer
        self._inventory = deepcopy(inventory)
        try:
            self._validate_inventory()
        except (KeyError, TypeError, ValueError) as exc:
            _invalid(f"Inconsistent host-owned agentic inventory: {exc}")

    def _validate_inventory(self):
        inventory = self._inventory
        _require(inventory["schema_version"] == 2 and inventory["coverage"]["complete"] is True,
                 "A complete version 2 inventory is required; older layouts require an explicit upgrade")
        _require(inventory["source_digest"] == digest(inventory["sources"]), "Inventory source digest does not match")
        _require(not any(row["severity"] in {"error", "pending"} for row in inventory["diagnostics"]),
                 "Inventory has unresolved coverage diagnostics")
        self._sources, self._packages, self._entries, self._assets, self._bindings = {}, {}, {}, {}, {}
        for source in inventory["sources"]:
            source_id = identifier(source["id"])
            _require(source_id not in self._sources and _bools(source, "enabled"), "Duplicate or invalid inventory source")
            self._sources[source_id] = source
        for package in inventory["packages"]:
            self._add_package(package)
        destinations = set()
        for asset in inventory["assets"]:
            self._add_asset(asset, destinations)
        for binding in inventory["bindings"]:
            self._add_binding(binding)

    def _add_package(self, package):
        package_id, files = identifier(package["id"]), package["files"]
        _require(package_id not in self._packages and _bools(package["native"], "enabled"), "Duplicate or invalid inventory package")
        _require(relative(package["path"]) == package_path(package_id), "Invalid or duplicate package destination")
        self._packages[package_id] = package
        _require(package_id != "user-preferences" or is_preferences(package["entries"], files), "Malformed user-preferences singleton")
        if "manifest_file" in package:
            item = package["manifest_file"]
            body, source = decoded(item["content_base64"]), self._sources.get(item["source_id"])
            manifest = read_yaml(body)
            _require(source is not None and item["source_path"] == package["path"] + "/agentic.yaml"
                     and item["sha256"] == digest(body) == source["files"].get(item["source_path"])
                     and manifest.get("id") == package_id and same_entries(manifest.get("entries", []), package),
                     "Invalid bundled package manifest or provenance")
        for path, item in files.items():
            relative(path)
            _require(item["sha256"] == digest(decoded(item["content_base64"])), "Inventory file digest does not match")
            _require(item["provenance"]["source_id"] in self._sources, "Inventory file has an unknown source")
        for entry in package["entries"]:
            ref = f"{package_id}/{identifier(entry['id'])}"
            _require(ref not in self._entries and entry["path"] in files, "Duplicate or missing inventory entry")
            _require(entry["kind"] != "template" or not package["native"]["enabled"],
                     "Imported templates must be isolated in inactive packages")
            self._entries[ref] = entry

    def _add_asset(self, asset, destinations):
        source_id, path, package = asset["source_id"], relative(asset["path"]), self._packages[asset["package_id"]]
        root, destination = package["path"] + "/", relative(asset["destination"])
        _require(source_id in self._sources and destination.startswith(root), "Asset has an unknown source, package or destination")
        _require(destination not in destinations, "Duplicate asset destination")
        destinations.add(destination)
        _require(package["files"][destination[len(root):]]["sha256"] == asset["sha256"], "Asset and package digests differ")
        _require(_bools(asset, "enabled", "template"), "Invalid asset activation state")
        _require(not asset["template"] or not package["native"]["enabled"],
                 "Imported template resources must be isolated in inactive packages")
        self._assets.setdefault((source_id, path), []).append(asset)
        if "native_source" in asset:
            alias = asset["native_source"]
            _require(_alias_target(alias) == path and set(alias) == {"source_id", "path"}
                     and alias["source_id"] in self._sources and source_id == "roles", "Invalid instruction source alias")
            self._assets.setdefault((alias["source_id"], alias["path"]), []).append(asset)

    def _add_binding(self, binding):
        key = binding["kind"], identifier(binding["native_id"])
        _require(key[0] in {"builtin", "role", "plugin", "extension", "skill"} and key not in self._bindings,
                 "Duplicate or unknown native binding")
        source, package = self._sources.get(binding["source_id"]), self._packages.get(binding["package_id"])
        _require(source is not None and package is not None, "Binding has an unknown source or package")
        _require(_bools(binding, "enabled", "template"), "Invalid binding activation state")
        _require(not binding["enabled"] or not binding["template"] and package["native"]["enabled"] and source["enabled"],
                 "Binding activation disagrees with its trusted package or source")
        _require(all(ref in self._entries for ref in binding["entry_refs"]), "Binding has an unknown entry")
        seen = set()
        for skill in binding.get("skills", ()):
            skill_id, ref = identifier(skill["native_skill_id"]), skill["canonical_entry"]
            _require(skill_id not in seen and ref in binding["entry_refs"] and self._entries[ref]["kind"] in {"skill", "template"},
                     "Invalid canonical native skill binding")
            seen.add(skill_id)
        self._bindings[key] = binding

    @property
    def layer(self):
        return self._layer

    def selection(self, profile, *, project_id=None, work_type=None, in_effect=None) -> dict:
        """The packages this agent may read; routing only, the caller authorizes the project.

        ``in_effect`` is what the extension registry's ``in_effect`` gave for the agent; it is read when omitted."""
        for key, value in (("project_id", project_id), ("work_type", work_type)):
            if value is not None and not isinstance(value, str):
                raise DomainError("invalid_agentic_selection", key + " must be a string")

        def read():
            validate = self.layer.catalog.validate
            report, hidden = validate(), self.hidden_extension_packages(profile, in_effect=in_effect)
            overseer = _role_id(profile) == OVERSEER_ROLE

            def eligible(package):
                known = self._packages.get(package["id"])
                return ((known is None or known["native"]["enabled"])
                        and (overseer or package.get("area") != "overseer") and package["id"] not in hidden
                        and (report["valid"] or validate(package_ids=[package["id"]])["valid"]))

            return {"package_ids": sorted(package["id"] for package in report["packages"] if eligible(package)),
                    "project_id": project_id, "work_type": work_type}

        return self.consistent(read)

    def hidden_extension_packages(self, profile, *, in_effect=None) -> frozenset:
        """Packages of extensions not in effect for the agent; the Learning Applier may read all that are not refused."""
        extensions = self.extensions
        packages = extensions.package_ids() if extensions is not None else None
        if not packages:
            return frozenset()
        role_id = _role_id(profile)
        if role_id == LEARNING_APPLIER_ROLE:
            kept = {item.package_id for item in extensions.list() if not item.refused_findings}
        else:
            if in_effect is None:
                in_effect = extensions.in_effect(_agent_id(profile), role=role_id)
            kept = {extension_package.package_id(extension_id) for extension_id, _, revision in in_effect if revision}
        return frozenset(packages - kept)

    @property
    def catalog_revision(self) -> str:
        result = self.layer.catalog.revision()
        if result["recovery_required"]:
            raise DomainError("agentic_unavailable", "Managed instruction recovery is required")
        return result["catalog_revision"]

    def change_marker(self):
        """Compared by callers to notice authored changes; None always counts as changed."""
        return self.layer.catalog.change_marker()

    def snapshot_active(self) -> bool:
        return self.layer.catalog.snapshot_active()

    @contextmanager
    def read_snapshot(self):
        try:
            with self.layer.catalog.read_snapshot():
                yield
        except AgenticError as exc:
            if exc.code == "revision_conflict":
                raise conflict() from exc
            raise DomainError("agentic_unavailable", exc.message, details={"agentic_code": exc.code}) from exc

    def consistent(self, reader, *, revision=None):
        """``reader()`` from one catalogue snapshot. ``reader`` may run again, so it must only read."""
        for _ in range(CONSISTENCY_ATTEMPTS):
            reading = False
            try:
                with self.read_snapshot():
                    if revision is not None and revision != self.catalog_revision:
                        break
                    reading = True
                    result = reader()
                    reading = False
                return result
            except DomainError as exc:
                # Only the snapshot's own check is retried; what the reader raises is its answer.
                if reading or exc.code != "agentic_revision_conflict":
                    raise
        raise conflict("Managed instructions changed during projection; retry with current configuration")

    def resource(self, source_id, source_path, *, symbol=None) -> dict:
        relative(source_path)
        assets = [asset for asset in self._assets.get((source_id, source_path), ()) if asset.get("symbol") == symbol]
        if len(assets) != 1:
            raise DomainError("agentic_resource_unavailable", "Managed source has no unique imported asset",
                              details={"source_id": source_id, "path": source_path, "symbol": symbol})
        package_id = assets[0]["package_id"]
        path = assets[0]["destination"][len(self._packages[package_id]["path"]) + 1:]
        try:
            return self.layer.catalog.read_resource(package_id, path, max_bytes=MAX_FILE_BYTES)
        except AgenticError as exc:
            if exc.code == "revision_conflict":
                raise conflict() from exc
            raise DomainError("agentic_resource_unavailable", exc.message,
                              details={"source_id": source_id, "path": source_path, "agentic_code": exc.code}) from exc

    def runtime_instructions(self):
        def read():
            revision, cached = self.catalog_revision, getattr(self, "_runtime_instruction_bytes", None)
            if cached is not None and cached[0] == revision:
                return Instructions(json.loads(cached[1])), cached  # A document of the caller's own, which it may change.
            instructions = from_catalog(
                lambda path: _bytes(self.resource("roles", "operations/runtime-instructions/" + path)).decode("utf-8"))
            return instructions, (revision, instructions.bytes())

        instructions, self._runtime_instruction_bytes = self.consistent(read)
        return instructions

    def tool_instructions(self):
        return self.consistent(lambda: ToolInstructions(
            _bytes(self.resource("roles", "operations/tool-instructions/messages.json"))))

    def _binding(self, kind, native_id, unavailable, message):
        binding = self._bindings.get((kind, native_id))
        if not binding or not binding["enabled"] or binding["template"]:
            raise _unavailable(unavailable, message)
        return binding

    def role_brief(self, native_package) -> dict:
        _require(native_package.kind == "role", "Native package kind does not match its requested binding")
        binding = self._binding("role", native_package.id, "role", "Native role has no active host-owned binding")

        def folder(ref):
            return self._packages[ref.split("/", 1)[0]]["path"] + "/"

        refs = [ref for ref in binding["entry_refs"]
                if self._entries[ref]["kind"] == "instruction" and folder(ref).startswith("roles/")]
        _require(len(refs) == 1, "Native role has no unique canonical instruction")
        ref, entry = refs[0], self._entries[refs[0]]
        if entry.get("native", {}).get("template"):
            raise _unavailable("role", "Template cannot become a native role instruction")
        expected = {"ref": ref, "kind": "instruction", "path": entry["path"], "root_path": folder(ref) + entry["path"]}

        def read():
            current = self.layer.catalog.read_entry(ref)
            described, body = current["entry"], current["body"]
            if (any(described[key] != value for key, value in expected.items())
                    or any(not isinstance(text, str) or not text.strip() for text in (body, described["revision"]))):
                raise _unavailable("role", "Canonical role instruction moved or is invalid")
            return {"body": body, "path": described["root_path"], "revision": described["revision"],
                    "sha256": "sha256:" + digest(body.encode("utf-8"))}

        return self.consistent(read)

    def plugin_package_id(self, native_id: str) -> str:
        return self._binding("plugin", native_id, "skill", "Plugin has no active host-owned binding")["package_id"]

    def native_skill_ids(self, kind, native_id) -> frozenset:
        """The skill ids of a native package that have exactly one canonical entry."""
        binding = self._bindings.get((kind, native_id)) or {}
        ids = [skill["native_skill_id"] for skill in binding.get("skills", ())]
        return frozenset(name for name in ids if ids.count(name) == 1)

    @staticmethod
    def _require_selected(package_id, selection, message):
        if package_id not in (selection.get("package_ids") or ()):
            raise _unavailable("skill", message)

    def skill_files(self, kind, native_package, native_skill_id, *, selection) -> dict[str, bytes]:
        _require(kind == native_package.kind, "Native package kind does not match its requested binding")
        binding = self._binding(kind, native_package.id, "skill", "Native skill has no active host-owned binding")
        if not any(skill["id"] == native_skill_id for skill in native_package.skills):
            raise _unavailable("skill", "Skill is not declared by the validated native package")
        refs = [skill["canonical_entry"] for skill in binding.get("skills", ()) if skill["native_skill_id"] == native_skill_id]
        _require(len(refs) == 1, "Native skill has no unique canonical entry")
        entry = self._entries[refs[0]]
        if entry.get("native", {}).get("template") or entry["kind"] != "skill":
            raise _unavailable("skill", "Template skill cannot become a native instruction")
        self._require_selected(refs[0].split("/", 1)[0], selection, "Native skill is outside the current selection")
        return self.consistent(lambda: self._skill_entry_files(refs[0], entry["path"], selection))

    def _skill_entry_files(self, ref, path, selection) -> dict[str, bytes]:
        """The files of one skill entry by path below the skill's own folder."""
        current = self.layer.catalog.read_entry(ref, selection=selection)
        described = current["entry"]
        if described["kind"] != "skill" or described["path"] != path or not described["applicable"]:
            raise _unavailable("skill", "Canonical skill moved or is no longer applicable")
        prefix = path[:len(path) - len(posixpath.basename(path))]
        result = {}
        for item in [path, *(resource["path"] for resource in current["resources"])]:
            _require(item.startswith(prefix), "Skill resource escaped its canonical root")
            result[relative(item[len(prefix):])] = _bytes(self.layer.catalog.read_resource(
                ref.split("/", 1)[0], item, selection=selection, max_bytes=MAX_FILE_BYTES))
        return result

    def extension_skills(self, package_id, *, selection) -> tuple[list, str | None]:
        """``([(name, frontmatter, entry, files), ...], None)``, or ``([], why)`` when one skill cannot be used."""
        self._require_selected(package_id, selection, "The extension's package is outside the current selection")

        def read():
            listed = self.layer.catalog.list(selection, kinds=["skill"], package_ids=[package_id], limit=1000)
            skills = []
            for item in sorted(listed["entries"], key=lambda entry: entry["entry_id"]):
                try:
                    files = self._skill_entry_files(item["ref"], item["path"], selection)
                except DomainError as exc:
                    if exc.code == "agentic_revision_conflict":
                        raise
                    return [], f"{exc.message}: {item['path']}"
                name, frontmatter, problem = extension_skill(item, files)
                if problem:
                    return [], problem
                skills.append((name, frontmatter, item, files))
            return skills, None

        return self.consistent(read)
