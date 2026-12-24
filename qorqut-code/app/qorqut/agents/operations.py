"""Canonical profile reads and deterministic owner-controlled configuration edits."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

import json
from uuid import UUID

from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import (ChangePreview, ChangeSet, DomainError, ExpectedTarget, FieldChange,
                                         PreparedChange, PreviewResource, Principal, ResourceRef, StructuredPreview,
                                         canonical_bytes, plain, utc_now)
from qorqut.composition.locations import agent_workspace, document_root
from qorqut.composition.policy import WORKER_NOTE_OPERATIONS, WORKER_ROLES
from qorqut_operations.project_lifecycle import active_project_ids
from . import plugin_defaults, roles
from .models import AgentProfile, PLUGIN_GRANT_SCHEMA, PROFILE_SCHEMA, REFERENCE_SCHEMA, GLOBAL_CAPABILITIES, scope_schema
from qorqut_operations.storage.files import RegisteredFileTarget, file_hash
from qorqut.management.identity import require_protected_control
from .icons import AGENT_ICONS
from .resolver import contract_tools_in_effect, effective_tool_policy

UUID_SCHEMA = ID_SCHEMA
EMAIL_MANAGEMENT_PLUGIN_ID = plugin_defaults.EMAIL_PLUGIN
DEFAULT_EMAIL_MANAGEMENT_CONFIG = plugin_defaults.default_config(EMAIL_MANAGEMENT_PLUGIN_ID)
EDITABLE = {key: value for key, value in PROFILE_SCHEMA["properties"].items()
            if key in {"name", "display_name", "runtime", "role", "scope", "assignment_brief", "plugins", "tool_policy", "presentation"}}
def published_email_management_pin(connection):
    """Exact reference to the newest published email-management v3 artifact, or None."""
    return plugin_defaults.published_pin(connection, EMAIL_MANAGEMENT_PLUGIN_ID)


def published_role_pin(connection, role_id):
    """Exact reference to the newest published version of a role artifact, or None."""
    rows = connection.execute("SELECT version, digest FROM artifacts WHERE kind='role' AND artifact_id=?", (role_id,)).fetchall()
    newest = max(rows, key=lambda row: tuple(int(part) for part in row["version"].split(".")), default=None)
    return None if newest is None else {"id": role_id, "version": newest["version"], "digest": newest["digest"]}


class AgentOperations:
    def __init__(self, resolver):
        self.resolver = resolver

    @staticmethod
    def _validate_role_lifecycle(operation, profile):
        """A profile outside the supported global roles can only be deactivated."""
        role_id = profile.data["role"]["id"]
        if role_id not in roles.SUPPORTED_GLOBAL_ROLES and not (operation == "agents_deactivate" and profile.data["status"] == "inactive"):
            raise DomainError("unsupported_role", "Only the supported global roles operate")

    @staticmethod
    def _validate_roster(operation, profile, before, uow):
        """An active profile is one supported global: one per singleton role.

        Deactivation stays available for every profile.
        """
        if profile.data["status"] != "active":
            return
        role_id = profile.role.id
        if role_id not in roles.SUPPORTED_GLOBAL_ROLES:
            raise DomainError("invalid_profile", "Active agents use one of the supported global roles: "
                              + ", ".join(sorted(roles.SUPPORTED_GLOBAL_ROLES)))
        if role_id in roles.REPEATABLE_GLOBAL_ROLES:
            return
        others = [row["agent_id"] for row in uow.connection.execute(
            "SELECT agent_id, profile_json FROM agent_profiles WHERE status='active' "
            "AND agent_id<>? ORDER BY agent_id", (profile.agent_id,)) if roles.profile_role(row) == role_id]
        if others:
            raise DomainError("roster_conflict", f"An active {role_id} agent is already registered",
                              details={"agent_ids": others})

    @staticmethod
    def _validate_worker_note_overrides(profile, before, packages):
        """Every worker always has the note tools in its projects: once the profile's role grants one
        of the five note operations, an agent-profile override may not deny it or hold it for signoff (an ``allow``
        override is the grant itself and stays valid). One saved before this rule is ignored at policy resolution
        rather than refused here, so a profile that still carries one can be edited for everything else; only setting
        or changing such an entry is refused."""
        role = packages[0] if packages else None
        if role is None or role.id not in WORKER_ROLES:
            return
        overrides = profile.data["tool_policy"]["overrides"]
        previous = before.data["tool_policy"]["overrides"] if before is not None else {}
        for name in sorted(WORKER_NOTE_OPERATIONS):
            if (role.manifest["default_tool_policy"].get(name) == "allow"
                    and overrides.get(name) in ("deny", "signoff") and previous.get(name) != overrides.get(name)):
                raise DomainError("invalid_profile",
                                  f"A worker always has the note tools: {name} cannot be denied or held for signoff",
                                  details={"operation": name, "mode": overrides[name]})

    def _require_target_authority(self, ctx, operation, identity, uow):
        """Profile edits are reserved to the owner."""
        require_protected_control(uow, ctx.principal_id, ctx.principal_kind, [identity])
        if ctx.principal_kind == "agent":
            raise DomainError("forbidden", "Only the installation owner can configure agents")

    def register(self, registry, application=None, *, extension_capabilities=()):
        """Register the agent tools. ``extension_capabilities`` are the global capabilities that the loaded contract
        extensions declare (``ExtensionSet.global_capabilities``): they join the registry's own, so the scope of
        ``agents_update`` offers them although the registry only takes them when each extension's
        install has succeeded. The profile check at call time (``AgentProfile.from_dict``) reads the registry then, so a
        capability of an extension whose install failed is still refused there."""
        if application:
            from .briefing import WorkBriefing
            self.resolver.work_briefing = WorkBriefing(application)
        read_schemas = {
            "agent_config_get": {"project_id": UUID_SCHEMA}, "agents_list": {"include_inactive": {"type": "boolean"}},
            "agents_get": {"agent_id": UUID_SCHEMA}, "permissions_get": {"agent_id": UUID_SCHEMA},
            "roles_list": {}, "roles_get": {"role": REFERENCE_SCHEMA}, "plugins_list": {}, "agents_icons_list": {},
        }
        for name, properties in read_schemas.items():
            required = ["agent_id"] if name == "agents_get" else ["role"] if name == "roles_get" else []
            registry.register(OperationDescriptor(name, {"type": "object", "properties": properties, "required": required},
                description=(instruction_text('operations-read-your-current-identity-role-grants-and-project') if name == "agent_config_get" else
                             instruction_text('operations-list-the-bundled-icons-a-worker-can-be') if name == "agents_icons_list" else ""),
                effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"project", "global", "agent_workspace"}),
                global_capability="read_global_context",
                resolve_namespace=self.roster_namespace if name == "agents_list" else None,
                read=lambda ctx, args, options, uow, operation=name: self.read(operation, ctx, args, options, uow)))
        editable = {**EDITABLE, "scope": scope_schema(GLOBAL_CAPABILITIES | frozenset(getattr(registry, "extension_global_capabilities", ()))
                                                      | frozenset(extension_capabilities))}
        mutations = {
            "agents_update": ({"agent_id": UUID_SCHEMA, "changes": {"type": "object", "additionalProperties": False, "properties": editable, "minProperties": 1}}, ["agent_id", "changes"]),
            "agents_deactivate": ({"agent_id": UUID_SCHEMA}, ["agent_id"]),
            "permissions_set": ({"agent_id": UUID_SCHEMA, "overrides": PROFILE_SCHEMA["properties"]["tool_policy"]["properties"]["overrides"]}, ["agent_id", "overrides"]),
            "plugins_enable": ({"agent_id": UUID_SCHEMA, "plugin": PLUGIN_GRANT_SCHEMA}, ["agent_id", "plugin"]),
            "plugins_disable": ({"agent_id": UUID_SCHEMA, "plugin_id": {"type": "string"}}, ["agent_id", "plugin_id"]),
        }
        for name, (properties, required) in mutations.items():
            registry.register(OperationDescriptor(name,
                {"type": "object", "properties": {**properties, "rationale": {"type": "string", "maxLength": 2000}}, "required": required},
                effect_kind="records", scope_kinds=frozenset({"project", "global"}),
                global_capability="manage_ecosystem_agents",
                resolve_namespace=self.mutation_namespace,
                prepare=lambda ctx, args, options, uow, operation=name: self.prepare(operation, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets))
        if application:
            self.register_targets(application)

    def register_targets(self, application):
        application.register_target_resolver("agent_names", self.resolve_name)
        application.register_target_resolver("agent_bootstrap_files", self.resolve_file_snapshot)

    @staticmethod
    def roster_namespace(ctx, arguments):
        if ctx.project_id is not None:
            raise DomainError("forbidden", "Select Global to read its agent roster")
        return "global"

    @staticmethod
    def mutation_namespace(ctx, arguments):
        return "global"

    @staticmethod
    def _access(ctx, row):
        if row is None:
            raise DomainError("not_found", "Agent profile does not exist")
        if not ctx.global_capabilities:
            raise DomainError("forbidden", "Ecosystem agent requires explicit global scope")

    def profile_view(self, row, connection):
        value = json.loads(row["profile_json"])
        if row["status"] == "retired":
            label = value.get("display_name") if isinstance(value, dict) else None
            return {"agent_id": row["agent_id"], "name": row["name"],
                "display_name": label if isinstance(label, str) and label else row["name"], "status": "retired",
                "profile_revision": row["revision"], "archival_record": True}
        return AgentProfile.from_dict(value, self.resolver.registry).to_dict()

    def read(self, operation, ctx, args, options, uow):
        if operation == "agent_config_get":
            if ctx.agent_id is None:
                raise DomainError("invalid_principal", "Self configuration requires an authenticated agent")
            config = self.resolver.resolve_agent_config(ctx.principal,
                project_id=args.get("project_id", ctx.project_id)).to_dict()
            result = {"effective_config": config}
            # MCP compact/context projections discard the live briefing. Avoid
            # assembling it first: its domain reads can be slow or unavailable
            # even when the mandatory configuration is healthy.
            if not options.omit_work_briefing:
                result["work_briefing"] = self.resolver.briefing(ctx.principal, config)
            return result
        if operation in {"roles_list", "plugins_list"}:
            kind = "role" if operation == "roles_list" else "plugin"
            rows = uow.connection.execute("SELECT kind,artifact_id,version,digest FROM artifacts WHERE kind=? "
                "ORDER BY artifact_id,version", (kind,))
            # Only a role an agent may hold is offered; every plugin artifact is.
            return {"roles" if kind == "role" else "plugins": [{"id": row["artifact_id"], "version": row["version"], "digest": row["digest"]}
                for row in rows if kind == "plugin" or row["artifact_id"] in roles.SUPPORTED_GLOBAL_ROLES]}
        if operation == "agents_icons_list":
            return {"icons": [{"id": icon, "label": label} for icon, label in AGENT_ICONS]}
        if operation == "roles_get":
            package = self.resolver.catalog.get("role", args["role"], connection=uow.connection)
            return {"role": {**package.ref, "manifest": plain(package.manifest), "brief": package.files[package.manifest["brief"]].decode()}}
        if operation == "agents_list":
            rows = uow.connection.execute("SELECT * FROM agent_profiles WHERE (? OR status='active') ORDER BY name,agent_id", (bool(args.get("include_inactive")),))
            return {"agents": [self.profile_view(row, uow.connection) for row in rows]}
        identity = args.get("agent_id", ctx.agent_id)
        row = uow.connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (identity,)).fetchone()
        self._access(ctx, row)
        if operation == "agents_get":
            return {"agent": self.profile_view(row, uow.connection)}
        if row["status"] == "retired":
            raise DomainError("inactive_agent", "Retired archival records have no active permission configuration")
        profile = AgentProfile.from_dict(json.loads(row["profile_json"]), self.resolver.registry, stored=True)
        role = self.resolver.catalog.get("role", profile.data["role"], connection=uow.connection)
        return {"agent_id": identity, "profile_revision": profile.revision,
                "overrides": plain(profile.data["tool_policy"]["overrides"]), "tools": effective_tool_policy(profile, role, self.resolver.registry, contract=contract_tools_in_effect(
                    getattr(self.resolver, "extensions", None), profile, connection=uow.connection))}

    def resolve_name(self, ctx, resource, uow):
        try:
            _, name = json.loads(resource.resource_id)
        except (ValueError, TypeError) as exc:
            raise DomainError("invalid_plan", "Invalid profile name expectation") from exc
        return uow.connection.execute("SELECT revision,agent_id FROM agent_profiles WHERE name=? AND status='active'", (name,)).fetchone()

    def resolve_file_target(self, resource):
        if resource.resource_type != "agent_bootstrap_files":
            raise DomainError("invalid_plan", "Not a registered agent bootstrap file")
        try:
            agent_id, leaf = json.loads(resource.resource_id)
            if str(UUID(agent_id)) != agent_id or leaf != "PLAN.md":
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise DomainError("invalid_plan", "Invalid initial agent document reference") from exc
        path = f"agents/{agent_id}/{leaf}"
        return RegisteredFileTarget(document_root(self.resolver.paths, None, path), path)

    def resolve_file_snapshot(self, ctx, resource, uow):
        digest = file_hash(self.resolve_file_target(resource).resolve())
        return {"content_hash": digest} if digest is not None else None

    def prepare(self, operation, ctx, args, options, uow):
        identity = args["agent_id"]
        old = uow.connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (identity,)).fetchone()
        self._access(ctx, old)
        # Profile, grant, runtime and retirement edits can disrupt Dev's session: owner only.
        self._require_target_authority(ctx, operation, identity, uow)
        if old["status"] != "active":
            raise DomainError("inactive_agent", "Inactive profiles cannot be edited through active agent operations")
        if options.expected_revision != old["revision"]:
            raise DomainError("revision_conflict", "Current profile revision is required", current_revision=old["revision"])
        before = AgentProfile.from_dict(json.loads(old["profile_json"]), self.resolver.registry, stored=True)
        if before.data["status"] != "active":
            raise DomainError("inactive_agent", "Inactive profiles cannot be edited through active agent operations")
        values = before.to_dict()
        values["profile_revision"] += 1
        workspace = agent_workspace(self.resolver.paths, identity)
        if operation == "agents_update":
            values.update(args["changes"])
        elif operation == "permissions_set":
            values["tool_policy"] = {"overrides": args["overrides"]}
        elif operation == "plugins_enable":
            values["plugins"] = [item for item in values["plugins"] if item["id"] != args["plugin"]["id"]] + [args["plugin"]]
        elif operation == "plugins_disable":
            values["plugins"] = [item for item in values["plugins"] if item["id"] != args["plugin_id"]]
        else:
            self._retirement_ready(identity, before, uow)
            values["status"] = "inactive"
        profile = AgentProfile.from_dict(values, self.resolver.registry)
        self._validate_role_lifecycle(operation, profile)
        self._validate_roster(operation, profile, before, uow)
        packages = self.resolver.packages_for_profile(profile, connection=uow.connection)
        self._validate_worker_note_overrides(profile, before, packages)
        if before and before.scope.to_dict() != profile.scope.to_dict():
            if not set(profile.scope.global_capabilities).issubset(ctx.global_capabilities):
                raise DomainError("forbidden", "A scope edit cannot exceed current authority")
        namespace = "ecosystem"
        expected = [ExpectedTarget(ResourceRef("agent_profiles", identity, None, namespace), revision=before.revision)]
        if before.data["name"] != profile.data["name"]:
            name_ref = ResourceRef("agent_names", canonical_bytes([namespace, profile.data["name"]]).decode(), None, namespace)
            if self.resolve_name(ctx, name_ref, uow):
                raise DomainError("duplicate_agent_name", "An active agent already uses this name in the selected scope")
            expected.append(ExpectedTarget(name_ref, exists=False))
        documents, effective = (), None
        if profile.data["status"] == "active":
            proposed = (profile, {"workspace": str(workspace)})
            snapshot = self.resolver._snapshot(Principal(identity, "agent"), None, proposed=proposed)
            documents, effective = snapshot["documents"].values(), self.resolver._compose(snapshot)
        # Deactivation composes no orientation. Project access is derived in each transaction: no project row is an
        # input of a global profile change, and none is pinned.
        for document in documents:
            expected.append(ExpectedTarget(ResourceRef("documents", document["id"], document["project_id"], document["namespace"]), revision=document["revision"], content_hash=document["content_hash"]))
        result = {"agent_id": identity, "profile_revision": profile.revision, "overrides": plain(profile.data["tool_policy"]["overrides"]), "effective_config_id": effective.effective_config_id if effective else None}
        resource = ResourceRef("agent_profiles", identity, None, namespace)
        profile_values = {"profile": profile.to_dict(), "workspace": str(workspace), "result": result}
        changes = [PreparedChange("record", resource, "replace_profile", profile_values)]
        principal_ref = ResourceRef("principals", identity, None, namespace)
        principal_row = uow.repository("principals").get(identity)
        expected.append(ExpectedTarget(principal_ref, revision=principal_row["revision"] if principal_row else None, exists=principal_row is not None))
        principal_values = {"display_name": profile.data["display_name"], "active": profile.data["status"] == "active"}
        changes.append(PreparedChange("record", principal_ref, "update_principal", principal_values))
        if profile.data["status"] != "active":
            for credential in uow.repository("credentials").list(filters={"principal_id": identity}, limit=200):
                if credential["revoked_at"] is None:
                    credential_ref = ResourceRef("credentials", credential["id"], None, namespace)
                    expected.append(ExpectedTarget(credential_ref, revision=credential["revision"]))
                    changes.append(PreparedChange("record", credential_ref, "revoke_credential", {"revoked_at": utc_now()}))
        old_data = before.to_dict()
        previous_plugins = {item["id"]: item for item in old_data.get("plugins", [])}
        next_plugins = {item["id"]: item for item in profile.to_dict()["plugins"]}
        effects = []
        if old_data.get("tool_policy", {"overrides": {}}) != profile.to_dict()["tool_policy"] and operation != "permissions_set":
            effects.append(("permissions_set", "tool_policy", old_data.get("tool_policy", {"overrides": {}}), profile.to_dict()["tool_policy"]))
        if old_data["role"] != profile.to_dict()["role"]:
            effects.append(("permissions_set", "role", old_data.get("role"), profile.to_dict()["role"]))
        if old_data["scope"] != profile.to_dict()["scope"]:
            effects.append(("permissions_set", "scope", old_data["scope"], profile.to_dict()["scope"]))
        for plugin_id in sorted(previous_plugins.keys() | next_plugins.keys()):
            if previous_plugins.get(plugin_id) != next_plugins.get(plugin_id):
                child = "plugins_enable" if plugin_id in next_plugins else "plugins_disable"
                if child != operation:
                    effects.append((child, "plugins." + plugin_id, previous_plugins.get(plugin_id), next_plugins.get(plugin_id)))
        for child, field, prior, after in effects:
            changes.append(PreparedChange("record", resource, "profile_effect", {"field": field, "before": prior, "after": after}, operation_name=child))
        preview_resource = PreviewResource("agent_profiles", identity, profile.data["display_name"])
        fields = [FieldChange(key, old_data.get(key), value) for key, value in profile.to_dict().items() if old_data.get(key) != value]
        fields.append(FieldChange("effective_permissions", self._tools_before(before, uow) if before else None, effective.to_dict()["tools"] if effective else None))
        if profile.data["status"] != "active":
            fields.append(FieldChange("credentials", "active scoped credentials", "revoked; history and documents preserved"))
        previews = [StructuredPreview(preview_resource, tuple(fields))]
        resources = [preview_resource]
        return ChangeSet(operation, 1, ctx.principal_id, "global", args,
            {"kind": "global", "project_ids": [], "agent_id": identity},
            tuple(expected), tuple(changes), ChangePreview(f"{operation.replace('_', ' ').title()}: {profile.data['display_name']}", args.get("rationale", ""),
                {"kind": "global", "project_ids": []}, tuple(resources), tuple(previews),
                ("Current database profile changes only when applied. Project preparation reconciles generated files without launching a session.",)),
            review_project_id=options.review_project_id or ctx.review_project_id, proposer_agent_id=ctx.agent_id)

    def _tools_before(self, before, uow):
        """The tools the profile gives before the change, for the preview. None when its role no longer loads: that agent has
        no tools, and a change that gives it a role that loads is its repair."""
        try:
            role = self.resolver.catalog.get("role", before.data["role"])
        except DomainError:
            return None
        return effective_tool_policy(before, role, self.resolver.registry, contract=contract_tools_in_effect(
            getattr(self.resolver, "extensions", None), before, connection=uow.connection))

    def validate_targets(self, ctx, plan, uow):
        from qorqut.catalog.packages import content_hash, relative_path
        profile = AgentProfile.from_dict(plan.changes[0].values["profile"], self.resolver.registry)
        self._require_target_authority(ctx, plan.operation_name, profile.agent_id, uow)
        self._validate_role_lifecycle(plan.operation_name, profile)
        self._recheck(ctx, plan, profile, uow)
        self.resolver.packages_for_profile(profile, connection=uow.connection)
        for expectation in plan.expected_targets:
            resource = expectation.resource
            if resource.resource_type != "documents" or not expectation.exists:
                continue
            row = uow.repository("documents", project_id=resource.project_id).get(resource.resource_id, required=True)
            project = uow.repository("projects").get(resource.project_id, required=True) if resource.project_id else None
            base = document_root(self.resolver.paths, project, row["path"])
            path = base / relative_path(row["path"])
            if row["availability"] != "ready" or path.is_symlink() or not base.resolve().is_relative_to(self.resolver.paths.operations) or not path.resolve().is_relative_to(base.resolve()):
                raise DomainError("document_conflict", "Reviewed mandatory source is no longer available at its registered path")
            try:
                from qorqut_operations.storage.safe_io import read_bytes
                digest = content_hash(read_bytes(path))
            except OSError as exc:
                raise DomainError("document_conflict", "Reviewed mandatory source is no longer readable") from exc
            if digest.removeprefix("sha256:") != (expectation.content_hash or "").removeprefix("sha256:"):
                raise DomainError("document_conflict", "Reviewed mandatory source changed outside the canonical document path")

    def _retirement_ready(self, identity, profile, uow):
        from qorqut_operations.tasks import CLOSED_STATES

        closed = set(CLOSED_STATES)
        for project_id in sorted(active_project_ids(uow.connection)):
            open_tasks = [row["id"] for row in uow.connection.execute("SELECT t.id,t.status FROM tasks t WHERE t.project_id=? AND t.archived=0 AND EXISTS (SELECT 1 FROM relationships e WHERE e.project_id=t.project_id AND e.from_type='task' AND e.from_id=t.id AND e.role='assigned_to' AND e.to_type='agent' AND e.to_id=?)", (project_id, identity)) if row["status"] not in closed]
            if open_tasks:
                raise DomainError("agent_has_open_tasks", "Reassign or complete outstanding tasks before retiring this agent", details={"project_id": project_id, "task_ids": open_tasks})

    def _recheck(self, ctx, plan, profile, uow):
        """The roster and manager rules against the profiles as they are now, when validating and when applying."""
        row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (profile.agent_id,)).fetchone()
        before = AgentProfile.from_dict(json.loads(row["profile_json"]), self.resolver.registry, stored=True) if row else None
        self._validate_roster(plan.operation_name, profile, before, uow)

    def apply(self, ctx, plan, uow):
        change = plan.changes[0]
        profile = AgentProfile.from_dict(change.values["profile"], self.resolver.registry)
        identity = profile.agent_id
        repository = uow.repository("agent_profiles")
        expectations = {target.resource: target for target in plan.expected_targets}
        self._require_target_authority(ctx, plan.operation_name, identity, uow)
        self._recheck(ctx, plan, profile, uow)
        for effect in plan.changes:
            values = plain(effect.values)
            revision = expectations[effect.resource].revision
            if effect.action == "update_principal":
                uow.repository("principals").update(effect.resource.resource_id, values, expected_revision=revision)
        if change.action == "replace_profile":
            if profile.data["status"] != "active":
                self._retirement_ready(identity, profile, uow)
            repository.update(identity, {"name": profile.data["name"], "status": profile.data["status"], "profile_json": profile.to_dict()}, expected_revision=profile.revision - 1)
        else:
            raise DomainError("invalid_plan", "Unexpected profile application action")
        for document in plan.changes:
            if document.action == "revoke_credential":
                uow.repository("credentials").update(document.resource.resource_id, plain(document.values), expected_revision=expectations[document.resource].revision)
        return plain(change.values["result"])
