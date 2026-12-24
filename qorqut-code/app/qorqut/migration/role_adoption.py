"""The update's agents step for a role the owner changed: which role is published, and whether every agent can be built.

``role_carry`` compares three roles. This module finds them among the stored versions of an installation, builds the
package to publish and judges the agents before and after the step. ``package_adoption`` calls it.

A stored version is the release's own when its ``role.yaml`` is on the shipped-role list, a carried one when its source is
named ``carried-from-<version>``, and otherwise the owner's. The owner's version came from the newest shipped version stored
before the owner's first own one. A carried version names the release it was made for: the next update compares with that
one, also for a version the owner made after it, and a second run of the same release has nothing to do. When another shipped
version was stored after that point, or the release a carried version names is not stored, the origin is not known, and
``role_carry`` then takes the stricter of both roles.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
import re
import tempfile

import yaml

from qorqut.catalog.packages import files_digest, load_package
from qorqut.migration import role_carry
from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.storage.structured import parse_yaml

CARRIED = "carried-from-"
MAIN_AGENT_UNUSABLE = "ordubashy_unusable"


def _number(version):
    return tuple(int(part) for part in version.split("."))


def _without_number(role):
    return {**role, "version": None, "external_connections": role.get("external_connections") or []}


def _texts(files, manifest):
    return {name: data for name, data in files.items() if name != manifest}


def _subtree(files, path):
    """The files of the skill whose ``SKILL.md`` is ``path``."""
    folder = str(PurePosixPath(path).parent) + "/"
    return {name: data for name, data in files.items() if name.startswith(folder)}


@dataclass(frozen=True)
class StoredRole:
    """One stored version of a role, read from its published bytes: an old version may no longer load as a package."""
    version: str
    digest: str
    folder: Path
    manifest: str
    source: str
    listed: frozenset = field(repr=False)

    @cached_property
    def files(self) -> dict:
        files = {path.relative_to(self.folder).as_posix(): path.read_bytes() for path in sorted(self.folder.rglob("*"))
                 if path.is_file() and not path.is_symlink()}
        if files_digest(files) != self.digest:
            raise DomainError("artifact_conflict", f"The stored bytes of role version {self.version} have changed")
        return files

    @cached_property
    def role(self) -> dict:
        return parse_yaml(self.files[self.manifest].decode("utf-8"))

    @property
    def carried_for(self) -> str | None:
        """The release version a carried role was made for, or None for any other version."""
        return self.source.removeprefix(CARRIED).replace("-", ".") if self.source.startswith(CARRIED) else None

    @cached_property
    def shipped(self) -> bool:
        path = self.folder / self.manifest
        return path.is_file() and (self.version, "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()) in self.listed


def stored_roles(connection, catalog, role_id) -> list[StoredRole]:
    """Every stored version of a role, oldest first."""
    listed = frozenset((row["version"], row["sha256"]) for row in role_carry.shipped_roles() if row["id"] == role_id)
    result = []
    for row in connection.execute("SELECT version, digest, stored_path, metadata_json FROM artifacts WHERE kind='role' "
                                  "AND artifact_id=? ORDER BY created_at, rowid", (role_id,)):
        metadata, folder = json.loads(row["metadata_json"]), Path(row["stored_path"])
        if not folder.resolve().is_relative_to(catalog.root / "artifacts"):
            raise DomainError("invalid_artifact", "Published artifact is outside its registered store")
        result.append(StoredRole(row["version"], row["digest"], folder, metadata["manifest_path"],
                                 str(metadata.get("source_id", "")), listed))
    return result


def origin(stored, current) -> StoredRole | None:
    """The shipped version ``current`` was made from, or None when the store does not tell."""
    if current.carried_for is not None:
        return next((item for item in stored if item.version == current.carried_for and item.shipped), None)
    before = stored[:stored.index(current)]
    for place in range(len(before) - 1, -1, -1):
        if before[place].carried_for is not None:      # what the owner changed after an update started from the carried role
            return None if any(item.shipped for item in before[place:]) else origin(stored, before[place])
    own = next((place for place, item in enumerate(before) if not item.shipped), len(before))
    if any(item.shipped for item in before[own:]):
        return None
    return next((item for item in reversed(before[:own]) if item.shipped), None)


class Package:
    """A package to publish. A printed plan shows its size, not its bytes."""

    def __init__(self, package):
        self.package = package

    def __str__(self):
        return f"{len(self.package.files)} files"


class RoleCarry:
    """The role each agent gets in one run of the step. ``ours`` are the release's role packages by role id."""

    def __init__(self, runtime, connection, ours):
        self.runtime, self.connection, self.ours = runtime, connection, ours
        self.carries, self._stored, self._decided = [], {}, {}

    def stored(self, role_id):
        if role_id not in self._stored:
            self._stored[role_id] = stored_roles(self.connection, self.runtime.catalog, role_id)
        return self._stored[role_id]

    def _held(self, key) -> bool:
        return self.connection.execute("SELECT 1 FROM artifacts WHERE kind='role' AND artifact_id=? AND version=? AND digest=?",
                                       key).fetchone() is not None

    def number_taken(self, role_id) -> bool:
        """The owner published a version of their own under the number of the release's role."""
        ours = self.ours[role_id]
        return any(item.version == ours.version and item.digest != ours.digest and not item.shipped
                   for item in self.stored(role_id))

    def target(self, reference):
        """``(reference, notes)`` of the role for an agent that holds ``reference``; ``reference`` itself when it stays.
        None leaves the agent to the ordinary rule: it holds a version of the release, and pins move forward."""
        role_id = reference["id"]
        if role_id not in self.ours or reference == self.ours[role_id].ref:
            return None
        key = (role_id, reference["version"], reference["digest"])
        if key not in self._decided:
            current = next((item for item in self.stored(role_id)
                            if (item.version, item.digest) == key[1:]), None) if self._held(key) else None
            if current is None or (current.shipped and not self.number_taken(role_id)):
                self._decided[key] = None
            else:
                self._decided[key] = self._carry(role_id, dict(reference), current)
        return self._decided[key]

    def _carry(self, role_id, reference, current):
        package = self.ours[role_id]
        if current.carried_for == package.version:
            return reference, []                       # this release was carried already
        old = current if current.shipped else origin(self.stored(role_id), current)
        ours = parse_yaml(package.files[package.manifest_path].decode("utf-8"))
        here = self.runtime.agentic_view.native_skill_ids("role", role_id)
        paths = {skill["path"] for role in (ours, current.role) for skill in role.get("skills", []) if skill["id"] in here}
        result = role_carry.carried_role(old and old.role, current.role, ours, self.runtime.registry, available_skills=paths,
                                         available_connections=tuple(self.runtime.resolver.native_connections or ()))
        role = result["role"]
        # A role made from this release's own needs nothing. Any other is published even when only the release's text changed:
        # the carried role is the record of the release that the owner's next change starts from.
        if old is not None and old.digest == package.digest and _without_number(role) == _without_number(current.role):
            return reference, []
        notes = self._notes(result, old, current)
        if _without_number(role) == _without_number(ours) and not self.number_taken(role_id):
            return package.ref, [f"role {role_id} {current.version} -> {package.version}, the release's own role", *notes]
        made = self._package(role, package, current)
        # A run that was interrupted may have published this role already.
        for item in self.stored(role_id):
            if (item.carried_for == package.version and _without_number(item.role) == _without_number(role)
                    and _texts(item.files, item.manifest) == _texts(made.files, made.manifest_path)):
                return ({"id": role_id, "version": item.version, "digest": item.digest},
                        [self._line(role_id, current, item.version, package), *notes])
        taken = {item.version for item in self.stored(role_id)} | {item["version"] for item in self.carries if item["id"] == role_id}
        number = _number(role["version"])
        while ".".join(map(str, number)) in taken:
            number = (*number[:-1], number[-1] + 1)
        if ".".join(map(str, number)) != role["version"]:
            made = self._package({**role, "version": ".".join(map(str, number))}, package, current)
        self.carries.append({"id": role_id, "version": made.version, "from": current.version,
                             "source": CARRIED + package.version.replace(".", "-"), "package": Package(made)})
        return made.ref, [self._line(role_id, current, made.version, package), *notes]

    @staticmethod
    def _line(role_id, current, version, package):
        return f"role {role_id} {current.version} -> {version}, release {package.version} with the owner's changes"

    @staticmethod
    def _notes(result, old, current):
        notes = []
        if old is None:
            notes.append("the shipped version this role came from is not known, so the stricter rule counts for each tool")
        for words, part in (("kept", "replaced"), ("could not be kept", "left_out")):
            notes += [f"{words}: {kind} {', '.join(names)}" for kind, names in result[part].items() if names]
        if old is not None and any(current.files.get(name, data) != data for name, data in old.files.items()
                                   if name != old.manifest):
            notes.append(f"the role's text follows the release; the owner's text stays stored in version {current.version}")
        return notes

    def _package(self, role, package, current):
        """The package of ``role``: the release's texts, and the owner's own files for a skill only the owner's role has."""
        files = {package.manifest_path: yaml.safe_dump(role, sort_keys=False, allow_unicode=True).encode("utf-8"),
                 role["brief"]: package.files[role["brief"]]}
        for skill in role["skills"]:
            files.update(_subtree(package.files, skill["path"]) or _subtree(current.files, skill["path"]))
        with folder(files) as root:
            return load_package(root, package.manifest_path, "role", self.runtime.registry)


class folder:
    """A private temporary folder that holds ``files``."""

    def __init__(self, files):
        self.files = files

    def __enter__(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="qorqbot-role-")
        root = Path(self._temporary.name).resolve()
        for name, data in self.files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return root

    def __exit__(self, *_):
        self._temporary.cleanup()


def publish(runtime, carry, invoke):
    """Publish one carried role through the owner's own operation: ``invoke(operation, arguments)``. Its source is
    registered only for this call."""
    package, sources = carry["package"].package, runtime.publisher.sources
    with folder(package.files) as root:
        sources[carry["source"]] = ("role", root, package.manifest_path)
        try:
            return invoke("roles_publish", {"source_id": carry["source"]})
        finally:
            del sources[carry["source"]]


# The codes whose messages hold at most the ids of roles, plugins and skills, and the messages that name one tool.
NAMES_ONLY = frozenset({"missing_artifact", "artifact_conflict", "invalid_scope", "registration_conflict", "inactive_agent",
                        "agentic_role_unavailable", "agentic_skill_unavailable"})
ONE_TOOL = re.compile(r"(?:Unknown canonical operation: |Operation |Owner-only operation cannot be granted: )[\w.-]+"
                      r"(?: does not support deterministic signoff)?")


def reason(error) -> str:
    """Why an agent cannot be built, in plain words for the two plugin cases, otherwise as the product says it. The product
    may quote a setting or a text of the profile: ``shown_reason`` is the form for the owner's screen."""
    if not isinstance(error, DomainError):             # instruction text that does not match this release's code
        return str(error)
    for code, pattern, words in (
            ("missing_artifact", r"(?:Unpublished plugin|Missing pinned plugin:) (.+)@[^@]+", "its plugin {} is not published any more"),
            ("missing_plugin_handler", r"Granted plugin (\S+) has no .+", "this release has no code for its plugin {}")):
        if error.code == code and (found := re.fullmatch(pattern, error.message)):
            return words.format(found[1])
    return f"{error.message} ({error.code})"


def shown_reason(error) -> str:
    """``reason`` without private content: a message that may quote a setting, a text or a file only says what failed."""
    if not isinstance(error, DomainError) or error.code == "instructions_out_of_date":
        return "the installed instructions do not match this release"
    text = reason(error)
    if text != f"{error.message} ({error.code})" or error.code in NAMES_ONLY or ONE_TOOL.fullmatch(error.message):
        return text
    if error.code == "invalid_plugin_config" and (found := re.match(r"([\w.-]+): ", error.message)):
        return f"the settings of its plugin {found[1]} are not valid for this release"
    return f"the check of its profile and instructions failed ({error.code})"


def builds(runtime) -> dict:
    """``{agent id: (name, role, the error that stops its build or None)}`` for every active agent, by the product's own
    function."""
    with runtime.database.read() as uow:
        agents = [(row["agent_id"], row["name"], json.loads(row["profile_json"])["role"]) for row in uow.connection.execute(
            "SELECT agent_id, name, profile_json FROM agent_profiles WHERE status='active' ORDER BY name")]
    result = {}
    for agent_id, name, role in agents:
        try:
            # Inside a snapshot of the caller the resolver keeps no record for a later build. That record holds a connection to the
            # instruction state open until the process ends, and with it the state's WAL, which the next instruction plan refuses.
            with runtime.resolver.require_agentic_view().read_snapshot():
                runtime.resolver.resolve_agent_config(Principal(agent_id, "agent"), include_preparation=False)
            problem = None
        except DomainError as error:                   # a new one: the caught error keeps the whole build alive
            problem = DomainError(error.code, error.message)
        except ValueError as error:                    # instruction text that does not match this release's code
            problem = ValueError(str(error))
        result[agent_id] = (name, role, problem)
    return result


def role_problem(runtime, reference) -> str | None:
    """Why the role itself cannot be used (its tool rules, a skill or an external connection), or None."""
    try:
        manifest = runtime.catalog.get("role", reference).manifest
    except DomainError as error:
        return error.message
    here = runtime.agentic_view.native_skill_ids("role", reference["id"])
    if gone := [skill["id"] for skill in manifest["skills"] if skill["id"] not in here]:
        return "Skills that are gone: " + ", ".join(gone)
    if gone := sorted(set(manifest.get("external_connections") or ()) - set(runtime.resolver.native_connections or ())):
        return "External connections that are gone: " + ", ".join(gone)
    return None


def main_agent(runtime) -> str | None:
    """The id of the installation's configured Ordubashy. His name plays no part, and a profile that cannot be used any more
    does not hide him, as it does in ``configured_ordubashy``."""
    with runtime.database.read() as uow:
        return uow.connection.execute("SELECT management_coordinator_id FROM installation WHERE id='service'").fetchone()[0]


def stopped(error) -> DomainError:
    """The refusal when the owner's main agent would not start after the update. The packaged app shows its message to the
    owner, so the full reason is in the details and in the cause."""
    refusal = DomainError(MAIN_AGENT_UNUSABLE, "The update was stopped, because Ordubashy cannot be started with this release: "
                          f"{shown_reason(error).rstrip('.')}.", details={"reason": reason(error)})
    refusal.__cause__ = error
    return refusal


def judge(runtime, before, main, unchanged=()) -> list[str]:
    """Refuse the step when an agent cannot be built at its end. One that could not be built at the start for the same
    reason, where the reason is not its role, is only named, but never ``main``, the configured Ordubashy. ``unchanged`` are
    the ids of the profiles that the step could not update for that reason."""
    named = []
    for agent_id, (name, role, error) in builds(runtime).items():
        if error is None:
            continue
        if agent_id == main:
            raise stopped(error)
        earlier, problem = before.get(agent_id, (None, None, None))[2], reason(error)
        if earlier is None or reason(earlier) != problem or role_problem(runtime, role) is not None:
            raise DomainError("agent_unusable", f"The agent {name} cannot be started with this release: {problem}")
        named.append(f"The agent {name} cannot be started with this release: {problem.rstrip('.')}. " +
                     ("Its role was not updated. The next update tries again." if agent_id in unchanged else "The update went on."))
    return named
