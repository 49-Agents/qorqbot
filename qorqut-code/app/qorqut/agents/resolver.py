from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
from threading import Lock, RLock, local
import time
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker
from qorqut_operations.contracts import (ArtifactRef, DomainError, InvocationContext, Principal, canonical_hash, new_id,
                                         plain, utc_now)
from qorqut_operations.policy import AgentPolicyBasis
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.storage import safe_io
from qorqut_operations.storage.database import unit_memo
from qorqut_operations.storage.structured import parse_yaml
from qorqut_system import platform

from qorqut.catalog.packages import (Catalog, content_hash, declared_plugin_tools, files_digest,
                                     native_skill_frontmatter, relative_path, visible_plugin_tools)
from qorqut.composition.files import lock_paths
from qorqut.composition.locations import agent_workspace, project_code, project_root
from qorqut.extension_package import package_id as extension_package_id
from qorqut.inbox.defaults import legacy_inbox_skill
from qorqut.instance_paths import InstancePaths
from . import cleanup_workflow, preferences
from .context import MAX_BRIEFING_CHARACTERS, MAX_CONTEXT_CHARACTERS, ContextSource, compose_context
from .models import AgentProfile, EffectiveAgentConfig
from .roles import SUPPORTED_GLOBAL_ROLES

PROFILE_CACHE_LIMIT = 128
CONFIG_CACHE_LIMIT = 128
FINGERPRINT_CACHE_LIMIT = 256
# Seconds one full verification of the instruction tree stands while no change is reported; only a hand edit of the
# tree goes unreported, and waits this long. Zero turns the reuse off.
SNAPSHOT_REUSE_SECONDS = 2.0
# ``seen``: (resolver, active project ids) of the latest snapshot on this thread, taken by ``invocation_context``.
_SNAPSHOT_PROJECTS = local()
BOOTSTRAP_KEYS = ("ecosystem", "ecosystem-agent", "foundation")
# Capabilities whose operations need the grant on the profile itself, whatever a role or provider default allows.
EXPLICIT_CAPABILITY_OPERATIONS = frozenset({"manage_calendar"})
_LIFECYCLE_EVENTS = ("startup", "resume", "clear", "compact", "fork", "prompt")
_DISCOVERABLE = "project_skill_after_preparation"


def _keep(cache, key, value, limit):
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _once_per_registry(resolver, name, lock, key, limit, compute):
    """``compute()`` once for ``key``, kept in the attribute ``name`` while the resolver has the same registry."""
    registry, cache, owner = resolver.registry, getattr(resolver, name), name + "_registry"
    with lock:
        if getattr(resolver, owner) is not registry:
            cache.clear()
            setattr(resolver, owner, registry)
        known = cache.get(key)
        if known is not None:
            cache.move_to_end(key)
            return known
    known = compute()
    with lock:
        if getattr(resolver, owner) is registry is resolver.registry:
            _keep(cache, key, known, limit)
    return known


def _is_frozen(registry):
    return getattr(registry, "frozen", False) is True


def _expert_class(resolver, principal_id):
    from qorqut.expert_agents.identity import class_for
    root = getattr(getattr(resolver, "paths", None), "expert_agents", None)
    return None if root is None else class_for(root, principal_id)


def _references(plugins):
    return tuple(ArtifactRef(id=item["id"], version=item["version"], digest=item["digest"], kind="plugin")
                 for item in plugins)


def _check_event(event, session_id, what):
    if event not in _LIFECYCLE_EVENTS or not isinstance(session_id, str) or not 1 <= len(session_id) <= 200:
        raise DomainError("validation_error", f"Invalid {what} lifecycle or session ID")


def _bare(digest):
    return (digest or "").removeprefix("sha256:")


def retired_skill(kind, skill) -> bool:
    return legacy_inbox_skill(kind, skill) or (kind == "role" and skill["id"] == "operations-delegation")


def contract_tools_in_effect(extensions, profile: AgentProfile, *, connection=None, in_effect=None):
    """``check(name)``: False for a tool of an extension that is not in effect for the agent, and for the tools that
    manage extensions while none is in use. ``in_effect`` is what ``ExtensionRegistry.in_effect`` gave; without it that
    is read on ``connection``."""
    from qorqut.extension_operations import MANAGING
    if extensions is None or not extensions.in_use():
        return lambda name: name not in MANAGING
    if not extensions.routes_tools():
        return lambda name: True
    agent = {"connection": connection, "role": profile.data["role"]["id"]}
    if in_effect is None:
        in_effect = extensions.in_effect(profile.agent_id, **agent)
    active = {None, *(item[0] for item in in_effect)}
    setup_tools = extensions.open_setup_tools(profile.agent_id, **agent)
    return lambda name: extensions.extension_of(name) in active or name in setup_tools


def effective_tool_policy(profile: AgentProfile, role: Any, registry: Any, *, packages=(), contract=None) -> list[dict]:
    """``contract`` is ``contract_tools_in_effect`` for the agent; a tool it refuses is not listed."""
    from qorqut.composition.policy import GLOBAL_DISCOVERY_OPERATIONS, HOST_STAGED_OPERATIONS, resolve_operation_policy
    overrides, role_id = profile.data["tool_policy"]["overrides"], profile.data["role"]["id"]
    held = profile.scope.global_capabilities
    granted = {item["id"] for item in profile.data["plugins"]}
    visible = {package.id: visible_plugin_tools(package) for package in packages if package.kind == "plugin"}
    discovery = GLOBAL_DISCOVERY_OPERATIONS | getattr(registry, "extension_global_discovery", frozenset())
    explicit = EXPLICIT_CAPABILITY_OPERATIONS | getattr(registry, "extension_global_capabilities", frozenset())

    def decide(name, **scope):
        return resolve_operation_policy(name, role.manifest["default_tool_policy"], overrides, registry,
                                        role_id=role_id, **scope)

    tools = []
    for metadata in registry.entries():
        name = metadata.name
        # The host stages its own operations as an agent's proposal; no agent calls them.
        if name in HOST_STAGED_OPERATIONS or contract is not None and not contract(name):
            continue
        decision, modes = decide(name), None
        if name in discovery and "read_global_context" in held:
            in_global = decide(name, scope="global")
            modes = {"project": decision.mode, "global": in_global.mode}
            if decision.mode == "deny":
                decision = in_global
        mode, origin = decision.mode, decision.provenance
        if origin == "agent_override":
            source = {"kind": "profile_override", "profile_revision": profile.revision}
        elif origin in ("role_default", "worker_note_tools"):
            source = {"kind": "role_default", "role": role.ref}
        else:
            core = origin == "core_default" or origin.startswith("global_table_")
            source = {"kind": "core_default" if core else "fallback"}
        try:
            descriptor = registry.get(name)
        except DomainError:
            descriptor = None
        requirement = capability = version = None
        aliases = []
        if descriptor:
            requirement, capability = descriptor.plugin_requirement, descriptor.global_capability
            version = descriptor.version
            aliases = [alias for alias in descriptor.aliases
                       if registry.required_plugin_for(alias) in (None, *granted)]
        if requirement and (requirement not in granted or name not in visible.get(requirement, ())):
            continue
        if capability in explicit and capability not in held:
            mode = "deny"
        denial = None
        if metadata.owner_only:
            mode, denial = "deny", "owner_only"
        elif "mcp" not in metadata.exposure:
            denial = "not_exposed_to_agent"
        elif descriptor is None:
            denial = "operation_unavailable"
        elif mode == "deny":
            denial = "policy_denied"
        elif capability == "manage_ecosystem_agents" and capability not in held:
            denial = "capability_not_granted"
        tools.append({"canonical_operation": name, "exposed_aliases": aliases, "input_schema_version": version,
                      "plugin_requirement": requirement, "effective_mode": mode,
                      "supports_signoff": metadata.supports_signoff, "source": source,
                      "available": descriptor is not None and denial is None,
                      **({"scope_modes": modes} if modes else {}), **({"denial_reason": denial} if denial else {})})
    return tools


def _stat(path: Path) -> tuple:
    try:
        info = path.stat()
    except OSError:
        return ("missing",)
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, path.is_symlink())


def _legacy_tree_signature(path: Path) -> tuple:
    return tuple((item.relative_to(path).as_posix(), _stat(item)) for item in sorted(path.rglob("*")))


_FOLDER_TIME_IS_LATE = platform.family() == "windows"  # there a folder's scan entry can carry older times


def _tree_signature(path: Path) -> tuple:
    """The value of ``_legacy_tree_signature`` at one ``lstat`` per entry, for a tree of plain files and folders."""
    entries = []

    def plain_tree(folder, prefix):
        with os.scandir(folder) as found:
            children = sorted(found, key=lambda child: child.name)
        for child in children:
            info = child.stat(follow_symlinks=False)
            is_folder = stat.S_ISDIR(info.st_mode)
            if not is_folder and not stat.S_ISREG(info.st_mode):
                return False
            if is_folder and _FOLDER_TIME_IS_LATE:
                info = os.lstat(child.path)
            name = prefix + child.name
            # Windows gives no file number in the scan's stat; inode() reads it.
            entries.append((name, (info.st_ino or child.inode(), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                                   False)))
            if is_folder and not plain_tree(child.path, name + "/"):
                return False
        return True

    try:
        if plain_tree(os.fspath(path), ""):
            return tuple(entries)
    except OSError:
        pass
    return _legacy_tree_signature(path)


class SnapshotReuse:
    """The last full verification of the instruction tree in this process: (revision, change marker, clock)."""

    def __init__(self, *, seconds: float = SNAPSHOT_REUSE_SECONDS, clock=time.monotonic):
        self.seconds, self.clock = seconds, clock
        self._mutex = Lock()
        self._record: tuple[str, Any, float] | None = None

    @property
    def enabled(self) -> bool:
        return self.seconds > 0

    def current(self, view) -> str | None:
        with self._mutex:
            record = self._record
        if record is None or not 0 <= self.clock() - record[2] < self.seconds:
            return None
        marker = view.change_marker()
        return record[0] if marker is not None and marker == record[1] else None

    def observe(self, view) -> tuple[Any, float] | None:
        """(marker, clock), to be read inside a read snapshot before its body."""
        at = self.clock()
        marker = view.change_marker()
        return None if marker is None else (marker, at)

    def remember(self, revision: str, observed: tuple[Any, float]) -> None:
        """Only after the snapshot's verifications passed; an older observation never replaces a newer one."""
        with self._mutex:
            if self._record is None or self._record[2] <= observed[1]:
                self._record = (revision, *observed)


def start_briefing(resolver, principal: Principal, data: dict, *, include_material=False) -> dict:
    """The live evidence beside the mandatory context, cut to the room that context leaves; ``resolver`` may lack
    ``startup_context``, ``activity`` and ``management``."""

    def told(source):
        answer = source.startup(principal, data, include_material=include_material)
        return answer if include_material else (answer, None)

    startup, activity, management = (getattr(resolver, name, None)
                                     for name in ("startup_context", "activity", "management"))
    text, team, intake = "", [], None
    if activity:
        text, team = told(activity)
        if management:
            more, intake = told(management)
            if more:
                text = f"{text}\n\n{more}".strip()
    room = MAX_CONTEXT_CHARACTERS
    if text:
        room -= len(data["mandatory_context"]["rendered"]) + 2048
    if startup:
        # The team's work and the intake stand beside the inventory: the coordinator's lists get what they leave.
        briefing = startup.bootstrap(principal, data, include_material=include_material,
                                     room=min(MAX_BRIEFING_CHARACTERS, room) - (len(text) + 2 if text else 0))
    else:
        briefing = resolver.briefing(principal, data)
    inventory = briefing.get("material")

    def material():
        return {"inventory": inventory, "team": team, "management": intake}

    if not activity:
        if include_material and inventory is not None:
            briefing["material"] = material()
        return briefing
    if not text:
        if include_material:
            briefing["material"] = material()
        return briefing
    rendered = briefing.get("rendered", "") + "\n\n" + text
    if include_material and (inventory is not None or len(rendered) > room):
        briefing["material"] = None if len(rendered) > room else material()
    if len(rendered) > room:
        rendered = "Before work, call agent_context_get(inventory=true) and follow next_cursor.\n\n" + text
    if len(rendered) > room:
        rendered = "Before work, finish agent_context_get(inventory=true) and agents_activity_list continuation pages."
    return {**briefing, "rendered": rendered, "character_count": len(rendered),
            "bundle_hash": content_hash(rendered.encode())}


_DRIFT = {
    "scoped_credential_unavailable": "The saved agent credential is missing, expired or revoked",
    "selected_skills_changed": "The selected skill instructions changed",
    "runtime_instructions_unprepared": "Managed runtime instructions require explicit agent preparation",
    "artifact_pins_changed": "The selected role or plugins changed",
    "tool_configuration_changed": "Generated Claude tool permissions need refreshing",
    "native_guidance_changed": "Managed native orientation changed; explicit agent preparation is required"}


def _unprepared(preparation, selected, runtime, repair_error):
    """The error of an agent that is not ready; a mere failure to probe the helper also changes the status."""
    drift = preparation.get("projection_drift", [])
    supported = selected and selected.get("compatibility", {}).get("supported")
    if supported and not repair_error and set(drift) == {"helper_probe_unavailable"}:
        preparation["status"] = "bootstrap_unavailable"
        return {"code": "bootstrap_unavailable", "retryable": True,
                "message": "The native helper readiness check is temporarily unavailable; retry automatically"}
    details = [_DRIFT.get(item, f"Generated file changed: {item}") for item in drift[:6]]
    if selected and not supported:
        details.append(f"The installed {runtime} version does not meet the preparation requirements")
    if repair_error:
        details.append(repair_error)
    return {"code": "reprepare_required", "message": ("; ".join(details) or "This agent has not been prepared")
            + ". Operator action: reprepare this agent from its saved profile. A new conversation cannot repair this "
              "configuration"}


class AgentConfigResolver:
    def __init__(self, database: Any, paths: InstancePaths, registry: Any, *, catalog: Catalog | None = None,
                 plugin_handlers: Mapping[str, Any] | None = None, native_connections: Mapping[str, Any] | None = None,
                 snapshot_reuse_seconds: float = SNAPSHOT_REUSE_SECONDS, clock=time.monotonic):
        self.database, self.paths, self.registry = database, paths, registry
        self.root, self.locks = paths.operations, lock_paths(paths)
        self.catalog = catalog or Catalog(database, paths.runtime, registry)
        self.plugin_handlers = dict(plugin_handlers or {})
        # Kept as given, not copied: the extensions' map answers for the moment it is read.
        self.native_connections = {} if native_connections is None else native_connections
        # Runtime composition sets both.
        self.agentic_view = self.extensions = None
        self._lock, self._profiles_lock = RLock(), RLock()
        self._cache: OrderedDict[str, EffectiveAgentConfig] = OrderedDict()
        self._profiles: OrderedDict[tuple[str, str], AgentProfile] = OrderedDict()
        self._fingerprints: OrderedDict[tuple, tuple[str, str]] = OrderedDict()
        self._profiles_registry: Any = None
        self._fingerprints_registry: Any = None
        self._snapshot_reuse = SnapshotReuse(seconds=snapshot_reuse_seconds, clock=clock)

    def _remembered_hashes(self, inputs: tuple | None, compute) -> tuple[str, str]:
        if inputs is None:
            return compute()
        return _once_per_registry(self, "_fingerprints", self._lock, inputs, FINGERPRINT_CACHE_LIMIT, compute)

    def _parsed_profile(self, principal_id: str, profile_json: str) -> AgentProfile:
        registry = self.registry

        def parse():
            return AgentProfile.from_dict(json.loads(profile_json), registry, stored=True)

        if not _is_frozen(registry) or not isinstance(profile_json, str):
            return parse()  # An open registry can still change the result.
        return _once_per_registry(self, "_profiles", self._profiles_lock, (principal_id, profile_json),
                                  PROFILE_CACHE_LIMIT, parse)

    def _workspace(self, agent_id: str) -> Path:
        """Resolved on disk once per unit of work; a refusal is not kept."""
        memo = unit_memo()
        key = (self, "workspace", agent_id)
        found = None if memo is None else memo.get(key)
        if found is None:
            found = agent_workspace(self.paths, agent_id)
            if memo is not None:
                memo[key] = found
        return found

    def profile(self, principal: Principal, *, connection=None) -> tuple[AgentProfile, dict]:
        if not isinstance(principal, Principal) or principal.kind != "agent":
            raise DomainError("invalid_principal", "An authenticated agent principal is required")
        if connection is None:
            with self.database.read() as uow:
                return self.profile(principal, connection=uow.connection)
        identity = principal.id
        actor = connection.execute("SELECT * FROM principals WHERE id=?", (identity,)).fetchone()
        row = connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (identity,)).fetchone()
        if not (actor and actor["kind"] == "agent" and actor["active"] and row and row["status"] == "active"):
            raise DomainError("inactive_agent",
                              "Agent identity is missing or inactive; read current configuration after preparation")
        profile = self._parsed_profile(identity, row["profile_json"])
        if profile.role.id not in SUPPORTED_GLOBAL_ROLES:
            raise DomainError("inactive_agent", "Agent uses an unsupported role and cannot operate")
        if ((profile.agent_id, profile.data["status"], profile.revision, profile.data["name"])
                != (identity, "active", row["revision"], row["name"]) or row["principal_id"] != identity):
            raise DomainError("profile_conflict", "Indexed identity and canonical profile disagree")
        if Path(row["workspace"]) != self._workspace(row["agent_id"]):
            raise DomainError("registration_conflict", "Agent workspace is not the registered identity's workspace")
        return profile, dict(row)

    # The Operations policy asks the next methods; other classes borrow some of them and may lack any attribute.

    def policy_basis(self, context: InvocationContext, uow) -> AgentPolicyBasis:
        """An agent's current overrides and role defaults. An Expert class has no profile: every tool but the message is
        denied unless a group of the class gives it."""
        expert = _expert_class(self, getattr(context, "principal_id", None))
        if expert is not None:
            from qorqut.expert_agents.access import group_grant
            given = group_grant(expert, getattr(self, "database", None), self.registry, self, uow=uow).tools
            return AgentPolicyBasis(defaults={**{entry.name: "deny" for entry in self.registry.entries()},
                                              "agents_message_send": "allow", **given},
                                    overrides={}, role={"id": "expert"}, revision=1)
        profile, _ = self.profile(context.principal, connection=uow.connection)
        role = self.catalog.get("role", plain(profile.data["role"]), connection=uow.connection)
        return AgentPolicyBasis(defaults=role.manifest["default_tool_policy"],
                                overrides=profile.data["tool_policy"]["overrides"], role=profile.data["role"],
                                revision=profile.revision)

    def operation_available(self, context: InvocationContext, basis: AgentPolicyBasis, descriptor, uow) -> bool:
        from qorqut.extension_operations import MANAGING
        extensions, name = getattr(self, "extensions", None), descriptor.name
        if name in MANAGING:
            return extensions is not None and extensions.in_use()
        owner = None if extensions is None else extensions.extension_of(name)
        if owner is None:
            return True
        role_id = basis.role["id"]
        if role_id == "expert":
            try:
                return getattr(extensions.get(owner, connection=uow.connection), "status", None) == "ready"
            except DomainError:
                return False
        agent = {"connection": uow.connection, "role": role_id}
        return (extensions.is_on(owner, context.principal_id, **agent)
                or name in extensions.open_setup_tools(context.principal_id, **agent))

    def plugin_declares(self, context: InvocationContext, basis: AgentPolicyBasis, descriptor, uow) -> bool:
        profile, _ = self.profile(context.principal, connection=uow.connection)
        for grant in profile.data["plugins"]:
            if grant["id"] == descriptor.plugin_requirement:
                package = self.catalog.get("plugin", grant, connection=uow.connection)
                return descriptor.name in declared_plugin_tools(package)
        return False

    def invocation_context(self, principal: Principal, *, project_id: str | None = None,
                           source: str = "mcp", session_registration_id: str | None = None,
                           review_project_id: str | None = None) -> InvocationContext:
        _SNAPSHOT_PROJECTS.seen = None
        data = self.resolve_agent_config(principal, project_id=project_id, include_preparation=False).data
        seen, _SNAPSHOT_PROJECTS.seen = _SNAPSHOT_PROJECTS.seen, None
        if seen is not None and seen[0] is self:
            allowed = seen[1]
        else:
            with self.database.read() as uow:
                allowed = active_project_ids(uow.connection)
        if review_project_id and review_project_id not in allowed:
            raise DomainError("forbidden", "Review project is outside the current scope")
        return InvocationContext(
            principal, project_id=data.get("project_id"), allowed_project_ids=allowed,
            global_capabilities=frozenset(data["scope"].get("global_capabilities", ())),
            profile_revision=data["profile_revision"], policy_revision=data["profile_revision"],
            role_artifact_ref=ArtifactRef(**data["role"]), enabled_plugin_refs=_references(data["plugins"]),
            source=source, session_registration_id=session_registration_id, review_project_id=review_project_id,
            configuration_revision=data["effective_config_id"])

    def runtime_context(self, principal, *, project_id=None, session_registration_id=None, review_project_id=None):
        """Identity and policy without the mandatory context: for trusted delivery and diagnostics, never for ordinary
        operations."""
        with self.database.read() as uow:
            profile, _ = self.profile(principal, connection=uow.connection)
            ctx = InvocationContext(
                principal, project_id=project_id, allowed_project_ids=active_project_ids(uow.connection),
                global_capabilities=frozenset(profile.scope.global_capabilities), profile_revision=profile.revision,
                policy_revision=profile.revision, role_artifact_ref=profile.role, source="mcp",
                session_registration_id=session_registration_id, review_project_id=review_project_id)
            return self.refresh_invocation_context(ctx, uow)

    def refresh_invocation_context(self, ctx: InvocationContext, uow) -> InvocationContext:
        if ctx.agent_id is None:
            return ctx
        if _expert_class(self, ctx.principal_id) is not None:
            if ctx.source != "mcp" or ctx.project_id is not None or ctx.review_project_id is not None:
                raise DomainError("forbidden", "Expert messages are limited to the global expert session")
            return replace(ctx, allowed_project_ids=frozenset(), global_capabilities=frozenset({"read_global_context"}),
                           profile_revision=1, policy_revision=1, role_artifact_ref=None, enabled_plugin_refs=())
        from qorqut_operations.project_lifecycle import require_active_project
        profile, _ = self.profile(ctx.principal, connection=uow.connection)
        require_active_project(uow.connection, ctx.project_id)
        projects = active_project_ids(uow.connection)
        if ctx.review_project_id and ctx.review_project_id not in projects:
            raise DomainError("forbidden", "The review project is no longer in the current agent scope")
        return replace(ctx, allowed_project_ids=projects,
                       global_capabilities=frozenset(profile.scope.global_capabilities),
                       profile_revision=profile.revision, policy_revision=profile.revision,
                       role_artifact_ref=profile.role, enabled_plugin_refs=_references(profile.data["plugins"]),
                       context_refresh_required=ctx.profile_revision != profile.revision)

    def validate_profileless_agent(self, ctx: InvocationContext, uow) -> bool:
        return (_expert_class(self, ctx.principal_id) is not None and ctx.source == "mcp"
                and ctx.project_id is None and ctx.review_project_id is None and not ctx.allowed_project_ids
                and ctx.global_capabilities == frozenset({"read_global_context"}) and ctx.profile_revision == 1
                and ctx.role_artifact_ref is None and not ctx.enabled_plugin_refs)

    def _snapshot(self, principal: Principal, project_id: str | None, *,
                  proposed: tuple[AgentProfile, dict] | None = None, agentic_revision: str | None = None) -> dict:
        """What a configuration is composed from, with its cache key. ``agentic_revision`` is given only when a
        verification of that revision is being reused."""
        from qorqut_operations.project_lifecycle import require_active_project
        with self.database.read() as uow:
            connection = uow.connection
            profile, row = proposed or self.profile(principal, connection=connection)
            require_active_project(connection, project_id)
            projects = [{**dict(project), "display_name": project["name"]} for project in connection.execute(
                "SELECT * FROM projects WHERE archived_at IS NULL ORDER BY id")]
            _SNAPSHOT_PROJECTS.seen = (self, frozenset(project["id"] for project in projects))
            registration = connection.execute(
                "SELECT * FROM machine_registrations WHERE principal_id=? AND workspace=?",
                (principal.id, row["workspace"])).fetchone()
            # Global scope names the registered owner, also an inactive one.
            owners = [owner[0] for owner in connection.execute(
                "SELECT p.display_name FROM installation i JOIN principals p ON p.id=i.owner_principal_id "
                "WHERE i.id='service'" + ("" if project_id is None else " AND p.active=1"))]
            # A bootstrap key in the selected project is read too, to be refused below.
            documents = [dict(item) for item in connection.execute(
                "SELECT * FROM documents WHERE ((project_id IS NULL AND namespace='global') OR project_id=?) "
                "AND json_extract(metadata_json, '$.bootstrap_key') IN (?,?,?) ORDER BY id",
                (project_id, *BOOTSTRAP_KEYS))]
            artifacts = []
            for kind, ref in [("role", profile.data["role"]), *(("plugin", item) for item in profile.data["plugins"])]:
                artifact = connection.execute(
                    "SELECT * FROM artifacts WHERE kind=? AND artifact_id=? AND version=? AND digest=?",
                    (kind, ref["id"], ref["version"], ref["digest"])).fetchone()
                if artifact is None:
                    raise DomainError("missing_artifact", f"Missing pinned {kind}: {ref['id']}@{ref['version']}")
                artifacts.append(artifact)
            extensions = getattr(self, "extensions", None)
            in_effect = () if extensions is None else extensions.in_effect(
                profile.agent_id, connection=connection, role=profile.data["role"]["id"])
        if "read_global_context" not in profile.scope.global_capabilities:
            raise DomainError("invalid_scope", "Ecosystem orientation requires read_global_context capability")
        selected, signatures = {}, []
        for doc in documents:
            key = json.loads(doc["metadata_json"])["bootstrap_key"]
            if doc["project_id"] is not None:
                problem = "Mandatory source has the wrong registered scope"
            elif key in selected:
                problem = "Multiple mandatory sources registered for"
            else:
                path = self.root / relative_path(doc["path"])
                problem = (None if path.resolve().is_relative_to(self.root) and not path.is_symlink()
                           else "Mandatory source escaped its registered scope")
            if problem:
                raise DomainError("context_scope_conflict", f"{problem}: {key}")
            signatures.append((key, doc["id"], doc["revision"], doc["content_hash"], doc["availability"], _stat(path)))
            selected[key] = {**doc, "absolute_path": path}
        for item in artifacts:
            path = Path(item["stored_path"])
            signatures.append((item["kind"], item["digest"], str(path), _tree_signature(path)))
        if agentic_revision is None:
            agentic_revision = self.require_agentic_view().catalog_revision
        pins = tuple((item["kind"], item["artifact_id"], item["version"], item["digest"]) for item in artifacts)

        def hashes():
            registry = self.registry
            fingerprint = canonical_hash({
                "agentic_catalog_revision": agentic_revision, "profile": profile.data, "workspace": row["workspace"],
                "target": project_id, "projects": projects, "owners": owners,
                "sources": [(key, doc["id"], doc["revision"], doc["content_hash"], doc["availability"])
                            for key, doc in sorted(selected.items())],
                "artifacts": list(pins), **({"extensions": [list(item) for item in in_effect]} if in_effect else {}),
                "operations": [(item.name, item.version, [(alias, registry.required_plugin_for(alias))
                                                          for alias in item.aliases], item.plugin_requirement)
                               for item in registry.installed()]})
            return fingerprint, canonical_hash({"fingerprint": fingerprint, "signatures": signatures})

        # With a frozen registry both hashes depend on these values alone; an unhashable one computes them each time.
        inputs = None
        if proposed is None and _is_frozen(self.registry):
            inputs = (agentic_revision, principal.id, row["profile_json"], row["workspace"], project_id,
                      tuple(tuple(project.items()) for project in projects), tuple(owners), pins, tuple(signatures),
                      in_effect)
            try:
                hash(inputs)
            except TypeError:
                inputs = None
        fingerprint, cache_key = self._remembered_hashes(inputs, hashes)
        return {"profile": profile, "row": row,
                "project": next((project for project in projects if project["id"] == project_id), None),
                "projects": projects, "documents": selected,
                "owner_name": ", ".join(owners) or "Owner", "agentic_catalog_revision": agentic_revision,
                "registration": dict(registration) if registration else None, "fingerprint": fingerprint,
                "cache_key": cache_key, "extensions": in_effect}

    def resolve_agent_config(self, principal: Principal, *, project_id: str | None = None,
                             session_registration: Mapping | str | None = None,
                             include_preparation: bool = True) -> EffectiveAgentConfig:
        from qorqut.agentic.view import CONSISTENCY_ATTEMPTS
        if not include_preparation and not session_registration:
            config = self._reused_config(principal, project_id)
            if config is not None:
                return config
        for _ in range(CONSISTENCY_ATTEMPTS):
            try:
                view = self.require_agentic_view()
                reuse = self._reuse_for(view)
                observed = None
                # A snapshot inside the caller's own is verified by the caller, so nothing is recorded for it.
                nested = reuse is not None and view.snapshot_active()
                with view.read_snapshot():
                    if reuse is not None and not nested:
                        observed = reuse.observe(view)
                    revision = None if observed is None else view.catalog_revision
                    config = self._resolve_agent_config(
                        principal, project_id=project_id, session_registration=session_registration,
                        include_preparation=include_preparation)
                if observed is not None:
                    reuse.remember(revision, observed)
                return config
            except DomainError as exc:
                if exc.code != "agentic_revision_conflict":
                    raise
        raise DomainError("agentic_revision_conflict", "Managed instructions kept changing during composition",
                          retryable=True)

    def _reuse_for(self, view) -> SnapshotReuse | None:
        reuse = getattr(self, "_snapshot_reuse", None)
        able = reuse is not None and reuse.enabled and all(
            callable(getattr(view, name, None)) for name in ("change_marker", "snapshot_active"))
        return reuse if able else None

    def _reused_config(self, principal: Principal, project_id: str | None) -> EffectiveAgentConfig | None:
        """None sends the call to the full path."""
        if getattr(self, "_snapshot_reuse", None) is None or self.agentic_view is None:
            return None
        view = self.agentic_view
        reuse = self._reuse_for(view)
        if reuse is None or view.snapshot_active() or (revision := reuse.current(view)) is None:
            return None
        snapshot = self._snapshot(principal, project_id, agentic_revision=revision)
        key, _ = self._config_key(snapshot)
        with self._lock:
            config = self._cache.get(key)
        return config if snapshot["agentic_catalog_revision"] == revision else None

    def _config_key(self, snapshot: dict) -> tuple[str, str | None]:
        key, home, provider = snapshot["cache_key"], None, getattr(self, "context_home", None)
        if provider:
            home = provider(snapshot["project"]["id"] if snapshot["project"] else None)
        return canonical_hash({"key": key, "context_home": home}) if home else key, home

    def _resolve_agent_config(self, principal: Principal, *, project_id: str | None = None,
                              session_registration: Mapping | str | None = None,
                              include_preparation: bool = True) -> EffectiveAgentConfig:
        snapshot = self._snapshot(principal, project_id)
        revision = snapshot["agentic_catalog_revision"]
        key, home = self._config_key(snapshot)
        with self._lock:
            config = self._cache.get(key)
        if config is None:
            config = self._compose(snapshot, context_home=home)
            self.check_agentic_revision(revision)
            with self._lock:
                _keep(self._cache, key, config, CONFIG_CACHE_LIMIT)
        self.check_agentic_revision(revision)
        if not include_preparation and not session_registration:
            return config  # immutable, so every such caller shares it
        data, registration, delivery = config.to_dict(), snapshot["registration"], None
        data["preparation"] = self.preparation_status(registration, data) if include_preparation else {}
        if session_registration:
            registration_id, session_id = ((session_registration, None) if isinstance(session_registration, str) else
                                           map(session_registration.get, ("registration_id", "session_id")))
            if not registration or registration["id"] != registration_id:
                raise DomainError("registration_conflict", "Session registration belongs to another prepared agent")
            row = None
            if session_id:
                with self.database.read() as uow:
                    row = uow.connection.execute(
                        "SELECT * FROM session_deliveries WHERE registration_id=? AND session_id=?",
                        (registration_id, session_id)).fetchone()
            if row:
                delivery = {**{name: row[name] for name in ("effective_config_id", "lifecycle_event", "emitted_at",
                                                            "bundle_hash")},
                            "current_vs_emitted": row["effective_config_id"] != data["effective_config_id"],
                            "observation": "emitted_by_hook_not_model_compliance"}
        data["delivery"] = delivery
        data["context_refresh_required"] = bool(session_registration
                                                and (delivery is None or delivery["current_vs_emitted"]))
        self.check_agentic_revision(revision)
        return EffectiveAgentConfig(data)

    def require_agentic_view(self):
        if self.agentic_view is None:
            raise DomainError("agentic_unavailable", "The verified managed instruction layer has not been attached")
        return self.agentic_view

    def check_agentic_revision(self, revision):
        if self.require_agentic_view().catalog_revision != revision:
            raise DomainError("agentic_revision_conflict", "Managed instructions changed during composition",
                              retryable=True)

    def native_guidance_digest(self, data):
        """Fingerprints the managed prose kept in native orientation files, for both readiness variants, so that no
        credential or process is probed."""
        from qorqut.agentic.text import render
        from qorqut.bootstrap.preparation import external_connections
        view = self.require_agentic_view()

        def refused(message):
            return DomainError("agentic_resource_unavailable", message)

        def read():
            software = render(view, "host", "app/qorqut/agentic/assets/software-ownership.md")
            if not isinstance(software, str) or not software.strip():
                raise refused("Managed software ownership guidance is empty")
            ordubashy, connections = data["role"]["id"] == "ordubashy", []
            for name in external_connections(self, data):
                connection = self.native_connections.get(name)
                if connection is None:
                    continue
                item = {"name": name, "server": connection.server, "guidance": connection.guidance(agentic_view=view),
                        **{key: connection.orientation(prepared, ordubashy, agentic_view=view)
                           for key, prepared in (("orientation_prepared", True), ("orientation_unprepared", False))}}
                if not all(isinstance(text, str) for text in item.values()):
                    raise refused("Managed native connection guidance must be text")
                connections.append(item)
            connections.sort(key=lambda item: (item["name"], item["server"]))
            return "sha256:" + canonical_hash({"schema_version": 1, "software_ownership": software,
                                               "connections": connections})

        return view.consistent(read)

    def managed_skills(self, profile, *, selection, in_effect=(), originals=None):
        """(metadata, {name: files}) of the agent's skills with the owner's rules applied; ``originals`` is filled with
        the files before those rules."""
        view = self.require_agentic_view()
        if isinstance(profile, Mapping):
            profile = AgentProfile(profile)

        def read():
            from qorqut.agentic import skill_rules
            from qorqut.bootstrap import email_guidance
            item = cleanup_workflow.skill_metadata(agentic_view=view)
            metadata, keys = [item], {item["name"]: skill_rules.CLEANUP_KEY}
            bodies = {item["name"]: cleanup_workflow.skill_files(agentic_view=view)}

            def add(item, content, key):
                metadata.append(item)
                bodies[item["name"]], keys[item["name"]] = content, key

            for package in self.packages_for_profile(profile):
                kind = package.kind
                for skill in package.skills:
                    if retired_skill(kind, skill):
                        continue
                    name = skill["name"]
                    if email_guidance.is_package(package):
                        content = email_guidance.skill_files(package, self.paths, agentic_view=view)
                    else:
                        content = view.skill_files(kind, package, skill["id"], selection=selection)
                    head = native_skill_frontmatter(kind, name, content)
                    if name in bodies:
                        raise DomainError("invalid_agentic_skill", "Multiple managed skills have the same native name")
                    add({**skill, "description": head["description"], "read_for": head.get("read_for"),
                         "owner": {"kind": kind, "id": package.id}, "version": package.version,
                         "digest": package.digest, "generated_path": f".claude/skills/{name}/SKILL.md",
                         "expected_discoverability": _DISCOVERABLE},
                        content, skill_rules.native_key(view, kind, package.id, skill["id"]))
            for item, content in self._extension_skills(view, selection, in_effect, taken=bodies):
                add(item, content, skill_rules.extension_key(item["owner"]["id"], item["id"]))
            if originals is not None:
                originals.clear()
                originals.update(bodies)
            applied, _ = skill_rules.apply_rules(view, {keys[name]: content for name, content in bodies.items()})
            for item in metadata:
                bodies[item["name"]], owner_rules = applied[keys[item["name"]]]
                item["materialization_hash"] = files_digest(bodies[item["name"]])
                if owner_rules:
                    item["owner_rules"] = owner_rules
            return metadata, bodies

        return view.consistent(read)

    def _extension_skills(self, view, selection, in_effect, *, taken):
        """[(metadata, files)]. A skill that breaks the rules or uses a ``taken`` name puts its extension out of effect
        for every agent and asks for a new composition."""
        extensions = getattr(self, "extensions", None)
        found, names = [], set(taken)
        for ext_id, version, revision in () if extensions is None else in_effect:
            package = extension_package_id(ext_id)
            if not revision or package not in (selection.get("package_ids") or ()):
                continue
            skills, problem = view.extension_skills(package, selection=selection)
            if not problem:
                problem = next((f"another skill is already named {name}" for name, *_ in skills if name in names), None)
            if problem:
                extensions.refuse(ext_id, f"A skill of its plugin part in the agentic layer cannot be used: {problem}")
                raise DomainError("agentic_revision_conflict", "An extension was taken out of effect during composition",
                                  retryable=True)
            for name, head, entry, content in skills:
                names.add(name)
                found.append(({"id": entry["entry_id"], "name": name, "description": head["description"],
                               "read_for": head.get("read_for"), "owner": {"kind": "extension", "id": ext_id},
                               "version": version, "digest": revision, "generated_path": f".claude/skills/{name}/SKILL.md",
                               "expected_discoverability": _DISCOVERABLE}, content))
        return found

    def code_workspace(self, project) -> str | None:
        if project is None or not project_code(self.paths, project).is_dir():
            return None
        return str(project_root(self.paths, project))

    def _compose(self, snapshot: dict, *, context_home: str | None = None) -> EffectiveAgentConfig:
        profile, project, in_effect = snapshot["profile"], snapshot["project"], snapshot["extensions"]
        workspace, revision = snapshot["row"]["workspace"], snapshot["agentic_catalog_revision"]
        packages = self.packages_for_profile(profile)
        role = packages[0]
        sources = {}
        for key, doc in snapshot["documents"].items():
            path, identity = doc["absolute_path"], doc["id"]
            if doc["availability"] != "ready":
                raise DomainError("context_unavailable", f"Mandatory source is {doc['availability']}: {identity}")
            try:
                content = safe_io.read_bytes(path)
            except OSError as exc:
                raise DomainError("missing_context", f"Missing mandatory document: {identity}") from exc
            if _bare(content_hash(content)) != _bare(doc["content_hash"]):
                raise DomainError("document_conflict",
                                  f"Externally edited mandatory source requires reconciliation: {identity}")
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DomainError("invalid_context", f"Mandatory source is not UTF-8: {identity}") from exc
            sources[key] = ContextSource(identity, text, doc["revision"], doc["content_hash"], str(path))
        view = self.require_agentic_view()
        sources["user-preferences/preferences"] = preferences.load_preferences(view)
        selection = view.selection(profile, project_id=project["id"] if project else None, in_effect=in_effect)
        guidance_digest = self.native_guidance_digest(profile.to_dict())
        config_id = "sha256:" + canonical_hash({"fingerprint": snapshot["fingerprint"],
                                                "native_guidance_digest": guidance_digest})
        contract = contract_tools_in_effect(getattr(self, "extensions", None), profile, in_effect=in_effect)
        tools = view.tool_instructions().metadata(
            effective_tool_policy(profile, role, self.registry, packages=packages, contract=contract))
        available = frozenset(tool["canonical_operation"] for tool in tools if tool["available"])
        skills, _ = self.managed_skills(profile, selection=selection, in_effect=in_effect)
        callbacks = dict.fromkeys(callback for name, callback in getattr(
            self.registry, "extension_operation_guidance", {}).items() if name in available)
        mandatory = compose_context(
            profile, role, sources, effective_config_id=config_id, workspace=workspace, project=project,
            allowed_projects=tuple(snapshot["projects"]), owner_name=snapshot["owner_name"],
            available_operations=available, context_home=context_home, agentic_view=view,
            code_workspace=self.code_workspace(project),
            extension_guidance=tuple(callback(view) for callback in callbacks))
        from qorqut.agentic.text import render
        session_note = render(view, "host", "app/qorqut/agentic/assets/inbox-session-note.md")
        if not session_note.strip() or len(session_note) > MAX_CONTEXT_CHARACTERS:
            raise DomainError("agentic_resource_unavailable", "Managed inbox session guidance is empty or oversized")
        self.check_agentic_revision(revision)
        return EffectiveAgentConfig({
            **profile.to_dict(), "workspace": workspace, "project_id": project["id"] if project else None,
            "project_revision": project["revision"] if project else None, "effective_config_id": config_id,
            "configuration_revision": config_id, "context_refresh_required": False,
            "agentic_catalog_revision": revision, "agentic_selection": selection, "inbox_session_note": session_note,
            **({"extensions_in_effect": [list(item) for item in in_effect]} if in_effect else {}),
            "native_guidance_digest": guidance_digest, "mandatory_context": mandatory, "skills": skills,
            "tools": tools, "preparation": {}, "delivery": None})

    def packages_for_profile(self, profile: AgentProfile, *, connection=None) -> tuple:
        if connection is None:
            with self.database.read() as uow:
                return self.packages_for_profile(profile, connection=uow.connection)
        scope = profile.scope.kind
        role = self.catalog.get("role", profile.data["role"], connection=connection)
        if scope not in role.manifest["scope_kinds"]:
            raise DomainError("invalid_scope", "Pinned role does not support this agent scope")
        packages = [role]
        for grant in profile.data["plugins"]:
            plugin = self.catalog.get("plugin", grant, connection=connection)
            if scope not in plugin.manifest["scope_kinds"]:
                raise DomainError("invalid_scope", f"Plugin {plugin.id} does not support this scope")
            schema = parse_yaml(plugin.files[plugin.manifest["config_schema"]].decode())
            problems = "; ".join(dict.fromkeys(
                f"{'.'.join(map(str, error.absolute_path)) or '$'}: {error.message}" for error in
                Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(plain(grant["config"]))))
            if problems:
                raise DomainError("invalid_plugin_config", f"{plugin.id}: {problems[:4000]}")
            handler = self.plugin_handlers.get(plugin.id)
            if handler is None:
                raise DomainError("missing_plugin_handler",
                                  f"Granted plugin {plugin.id} has no trusted application handler")
            handler(plugin)
            packages.append(plugin)
        return tuple(packages)

    def preparation_status(self, registration: dict | None, config: dict) -> dict:
        unseen = {"personal_sources": "not_inspected", "managed_sources": "not_inspected"}
        if not registration:
            return {"ready": False, "registration_id": None, "status": "unprepared", "projection_drift": [],
                    "missing_artifacts": [], **unseen}
        from qorqut.bootstrap.client import auth_headers
        from qorqut.bootstrap.diagnostics import prepared_helpers
        from qorqut.bootstrap.preparation import inspect_projection
        from qorqut.bootstrap.tool_permissions import changed
        from qorqut_agentic.behavior.instructions import HELPER, SNAPSHOT
        workspace, credential_id = registration["workspace"], registration["credential_id"]
        projection, compatibility = (json.loads(registration[key]) for key in ("projection_json", "compatibility_json"))
        with self.database.read() as uow:
            credential = uow.repository("credentials").get(credential_id) if credential_id else None
        try:
            token = auth_headers({"workspace": workspace, "credential_file": ".qorqut/credential"})["Authorization"][7:]
        except DomainError:
            token = None
        drift = set()
        if (not credential or credential["principal_id"] != config["agent_id"] or credential["revoked_at"]
                or credential["expires_at"] and credential["expires_at"] <= utc_now()
                or token is None or hashlib.sha256(token.encode()).hexdigest() != credential["token_hash"]):
            drift.add("scoped_credential_unavailable")
        helpers = prepared_helpers(projection, workspace)
        if not helpers["ready"]:
            drift.add(helpers["reason"])
        if projection.get("selected_skills") != {item["name"]: item["materialization_hash"]
                                                 for item in config["skills"]}:
            drift.add("selected_skills_changed")
        files = projection.get("files", {})
        if SNAPSHOT not in files or HELPER not in files:
            drift.add("runtime_instructions_unprepared")
        elif files[SNAPSHOT] != content_hash(self.require_agentic_view().runtime_instructions().bytes()):
            drift.add("selected_skills_changed")
        guidance = projection.get("native_guidance_digest")
        if (not isinstance(guidance, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", guidance)
                or guidance != config["native_guidance_digest"]):
            drift.add("native_guidance_changed")
        if projection.get("artifact_refs") != {"role": config["role"], "plugins": [
                {key: item[key] for key in ("id", "version", "digest")} for item in config["plugins"]]}:
            drift.add("artifact_pins_changed")
        tools_changed = changed(workspace, projection, config["tools"])
        runtimes = {}
        for runtime, report in compatibility.get("runtimes", {"claude-code": compatibility}).items():
            found = drift.union(inspect_projection(Path(workspace), projection, runtime=runtime))
            # Only Claude keeps tool permissions in generated files; for Codex they are live service policy.
            if runtime == "claude-code" and tools_changed:
                found.add("tool_configuration_changed")
            runtimes[runtime] = {"ready": not found and report.get("supported") is True,
                                 "projection_drift": sorted(found), "compatibility": report}
        ready = any(item["ready"] for item in runtimes.values())
        return {"ready": ready, "runtimes": runtimes, "helper": helpers, "registration_id": registration["id"],
                "settings_digest": registration["settings_digest"], "skills_digest": registration["skills_digest"],
                "compatibility": compatibility, "projection_drift": [] if ready else sorted(
                    {item for row in runtimes.values() for item in row["projection_drift"]}),
                "missing_artifacts": [], "status": "prepared" if ready else "reprepare_required",
                "prepared_profile_revision": registration["profile_revision"], **unseen}

    def briefing(self, principal: Principal, config: dict) -> dict:
        builder = getattr(self, "work_briefing", None)
        if builder is None:
            text = self.require_agentic_view().runtime_instructions().render("briefing-runtime-unavailable")
            return {"rendered": text, "available": False}
        return builder.build(principal, config)

    def start_briefing(self, principal: Principal, data: dict, *, include_material=False) -> dict:
        return start_briefing(self, principal, data, include_material=include_material)

    def bootstrap(self, principal: Principal, *, registration_id: str, session_id: str, event: str,
                  last_effective_config_id: str | None = None, runtime: str = "claude-code") -> dict:
        from qorqut.bootstrap.tool_permissions import preparation_lock
        with preparation_lock(self.paths, principal.id), self.require_agentic_view().read_snapshot():
            return self._bootstrap(principal, registration_id=registration_id, session_id=session_id, event=event,
                                   last_effective_config_id=last_effective_config_id, runtime=runtime)

    def _bootstrap(self, principal: Principal, *, registration_id: str, session_id: str, event: str,
                   last_effective_config_id: str | None, runtime: str) -> dict:
        from qorqut.bootstrap.preparation import RUNTIMES
        if runtime not in RUNTIMES:
            raise DomainError("unsupported_runtime", "Unsupported agent CLI")
        _check_event(event, session_id, "bootstrap")

        def resolve():
            return self.resolve_agent_config(principal, session_registration={"registration_id": registration_id,
                                                                              "session_id": session_id})

        def skills():
            from qorqut.bootstrap import skill_refresh
            return skill_refresh.refresh(self, principal, config, registration_id, runtime)

        def permissions():
            from qorqut.bootstrap.tool_permissions import refresh
            return runtime == "claude-code" and refresh(self, principal, config, registration_id)

        config, repair_error = resolve(), None
        for refreshed, failure in ((skills, "changed skill instructions"), (permissions, "generated tool permissions")):
            try:
                if refreshed():
                    config = resolve()
            except DomainError as exc:
                repair_error = exc.message
                break
            except (OSError, ValueError, TypeError, KeyError):
                repair_error = f"The {failure} could not be refreshed safely"
                break
        data, config_id = config.to_dict(), config.effective_config_id
        preparation = data["preparation"] = dict(data["preparation"])
        selected = preparation.get("runtimes", {}).get(runtime)
        if selected is not None:
            preparation.update(selected, runtime=runtime)
            if not selected["ready"]:
                preparation["status"] = "reprepare_required"
        elif runtime != "claude-code":
            preparation["ready"] = False
        if not preparation["ready"]:
            return {"ready": False, "effective_config_id": config_id,
                    "error": _unprepared(preparation, selected, runtime, repair_error), "preparation": preparation}
        delivery = getattr(self, "timeline_delivery", None)
        if delivery:
            try:
                delivery.start(principal.id, session_id, event, last_effective_config_id)
            except Exception:
                logging.getLogger(__name__).exception("Timeline delivery start failed for %s", principal.id)
        changed = last_effective_config_id != config_id or data["context_refresh_required"]
        available = {tool["canonical_operation"] for tool in data["tools"] if tool["available"]}
        rules = {skill["name"]: skill.get("owner_rules") for skill in data.get("skills", [])}
        result = {"ready": True, "effective_config_id": config_id,
                  "agentic_catalog_revision": data["agentic_catalog_revision"], "refresh_required": changed,
                  "reload_skills": event != "prompt", "preparation": preparation,
                  "owner_rules": {name: rule["hash"] for name, rule in rules.items()
                                  if isinstance(rule, dict) and isinstance(rule.get("hash"), str)}}
        view = getattr(self, "agentic_view", None)
        if view is not None:
            # The general preferences as they are now: the hook gives them to a conversation that does not hold them.
            from qorqut.bootstrap.owner_rules import PREFERENCES_TEXT_LIMIT
            source = preferences.load_preferences(view)
            result["preferences"] = {"hash": source.content_hash,
                                     **({"text": source.text} if len(source.text) <= PREFERENCES_TEXT_LIMIT else {})}
        result["inbox_available"] = "inbox_list" in available
        if result["inbox_available"]:
            result["inbox_session_note"] = data["inbox_session_note"]
        # The per-prompt Context reminder is only for an agent that can act on it.
        result["context_reads_available"] = {"context_expand", "context_find", "context_home",
                                             "context_object"} <= available
        if event != "prompt" or changed:
            result["mandatory_context"] = data["mandatory_context"]
            result["work_briefing"] = start_briefing(self, principal, data)
        management = getattr(self, "management", None)
        if management and (first := management.first_conversation(principal)):
            result["first_conversation"] = first
        if event == "resume":
            from qorqut.native_chat.compaction import resume_cut_note
            if note := resume_cut_note(self.database, principal.id, session_id):
                result["resume_cut_note"] = note
        return result

    def record_delivery(self, principal: Principal, *, registration_id: str, session_id: str,
                        effective_config_id: str, bundle_hash: str, event: str, emitted_at: str) -> dict:
        from qorqut_operations.application import Application
        try:
            if datetime.fromisoformat(emitted_at).utcoffset() is None:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise DomainError("validation_error", "Emission time requires an ISO timestamp with timezone") from exc
        key = {"registration_id": registration_id, "session_id": session_id}
        config = self.resolve_agent_config(principal, session_registration=key)
        if (config.effective_config_id, config.data["mandatory_context"]["bundle_hash"]) != (
                effective_config_id, bundle_hash):
            raise DomainError("stale_delivery", "Current configuration changed before the delivery receipt")
        _check_event(event, session_id, "delivery")
        values = {**key, "effective_config_id": effective_config_id, "bundle_hash": bundle_hash,
                  "lifecycle_event": event, "emitted_at": emitted_at,
                  "metadata_json": {"observed": "hook_emitted", "model_compliance": "not_observed"}}
        with self.database.transaction() as uow:
            Application.ensure_writes_open(uow)
            self.profile(principal, connection=uow.connection)
            repository = uow.repository("session_deliveries")
            rows = repository.list(filters=key, limit=1)
            if rows:
                repository.update(rows[0]["id"], values, expected_revision=rows[0]["revision"])
            else:
                repository.insert({"id": new_id(), **values})
        return {"recorded": True, "effective_config_id": effective_config_id, "observation": "hook_emitted"}


def resolve_agent_config(resolver: AgentConfigResolver, principal: Principal, *, project_id=None,
                         session_registration=None, include_preparation: bool = True) -> EffectiveAgentConfig:
    return resolver.resolve_agent_config(principal, project_id=project_id, session_registration=session_registration,
                                         include_preparation=include_preparation)
