from __future__ import annotations

import json
from uuid import UUID

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import (ChangePreview, ChangeSet, DomainError, ExpectedTarget, FieldChange,
                                         PreparedChange, PreviewResource, Principal, ResourceRef, StructuredPreview,
                                         canonical_bytes, plain, utc_now)
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.storage import safe_io
from qorqut_operations.storage.files import RegisteredFileTarget, file_hash

from qorqut.composition.locations import agent_workspace, document_root
from qorqut.composition.policy import WORKER_NOTE_OPERATIONS, WORKER_ROLES
from qorqut.management.identity import require_protected_control
from . import roles
from .icons import AGENT_ICONS
from .models import (GLOBAL_CAPABILITIES, PLUGIN_GRANT_SCHEMA, PROFILE_SCHEMA, REFERENCE_SCHEMA, AgentProfile,
                     scope_schema)
from .resolver import contract_tools_in_effect, effective_tool_policy

NAMESPACE = "ecosystem"
_FIELDS = PROFILE_SCHEMA["properties"]
_EDITABLE = ("name", "display_name", "runtime", "role", "scope", "assignment_brief", "plugins", "tool_policy",
             "presentation")


def published_role_pin(connection, role_id):
    rows = connection.execute("SELECT version, digest FROM artifacts WHERE kind='role' AND artifact_id=?",
                              (role_id,)).fetchall()
    if not rows:
        return None
    newest = max(rows, key=lambda row: tuple(map(int, row["version"].split("."))))
    return {"id": role_id, "version": newest["version"], "digest": newest["digest"]}


def _ref(kind, identity):
    return ResourceRef(kind, identity, None, NAMESPACE)


def _stored(connection, agent_id):
    return connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()


class AgentOperations:
    def __init__(self, resolver):
        self.resolver = resolver

    def _profile(self, value, **options):
        return AgentProfile.from_dict(json.loads(value) if isinstance(value, str) else value, self.resolver.registry,
                                      **options)

    @staticmethod
    def _validate_role(operation, profile):
        """A profile outside the supported global roles can only be deactivated."""
        if profile.data["role"]["id"] not in roles.SUPPORTED_GLOBAL_ROLES and not (
                operation == "agents_deactivate" and profile.data["status"] == "inactive"):
            raise DomainError("unsupported_role", "Only the supported global roles operate")

    @staticmethod
    def _validate_roster(profile, uow):
        """At most one active agent holds a role that is not repeatable."""
        role_id = profile.role.id
        if profile.data["status"] != "active":
            return
        if role_id not in roles.SUPPORTED_GLOBAL_ROLES:
            raise DomainError("invalid_profile", "Active agents use one of the supported global roles: "
                              + ", ".join(sorted(roles.SUPPORTED_GLOBAL_ROLES)))
        if role_id in roles.REPEATABLE_GLOBAL_ROLES:
            return
        others = [row["agent_id"] for row in uow.connection.execute(
            "SELECT agent_id,profile_json FROM agent_profiles WHERE status='active' AND agent_id<>? ORDER BY agent_id",
            (profile.agent_id,)) if roles.profile_role(row) == role_id]
        if others:
            raise DomainError("roster_conflict", f"An active {role_id} agent is already registered",
                              details={"agent_ids": others})

    @staticmethod
    def _validate_worker_note_overrides(profile, before, packages):
        """Refuses only a new or changed override: one saved before this rule is ignored when the policy is resolved."""
        if not packages or packages[0].id not in WORKER_ROLES:
            return
        granted = packages[0].manifest["default_tool_policy"]
        overrides = profile.data["tool_policy"]["overrides"]
        previous = {} if before is None else before.data["tool_policy"]["overrides"]
        for name in sorted(WORKER_NOTE_OPERATIONS):
            mode = overrides.get(name)
            if granted.get(name) == "allow" and mode in ("deny", "signoff") and mode != previous.get(name):
                raise DomainError("invalid_profile",
                                  f"A worker always has the note tools: {name} cannot be denied or held for signoff",
                                  details={"operation": name, "mode": mode})

    @staticmethod
    def _require_owner(ctx, identity, uow):
        require_protected_control(uow, ctx.principal_id, ctx.principal_kind, [identity])
        if ctx.principal_kind == "agent":
            raise DomainError("forbidden", "Only the installation owner can configure agents")

    def register(self, registry, application=None, *, extension_capabilities=()):
        """``extension_capabilities`` are offered in the schema before the registry has them; a call checks the
        registry."""
        if application:
            from .briefing import WorkBriefing
            self.resolver.work_briefing = WorkBriefing(application)
        agent, role = {"agent_id": ID_SCHEMA}, {"role": REFERENCE_SCHEMA}
        help_texts = {"agent_config_get": "operations-read-your-current-identity-role-grants-and-project",
                      "agents_icons_list": "operations-list-the-bundled-icons-a-worker-can-be"}
        for name, properties, required in (
                ("agent_config_get", {"project_id": ID_SCHEMA}, []),
                ("agents_list", {"include_inactive": {"type": "boolean"}}, []), ("agents_get", agent, ["agent_id"]),
                ("permissions_get", agent, []), ("roles_list", {}, []), ("roles_get", role, ["role"]),
                ("plugins_list", {}, []), ("agents_icons_list", {}, [])):
            registry.register(OperationDescriptor(
                name, {"type": "object", "properties": properties, "required": required},
                description=instruction_text(help_texts[name]) if name in help_texts else "", effect_kind="read",
                supports_signoff=False, scope_kinds=frozenset({"project", "global", "agent_workspace"}),
                global_capability="read_global_context",
                resolve_namespace=self.roster_namespace if name == "agents_list" else None,
                read=lambda ctx, args, options, uow, operation=name: self.read(operation, ctx, args, options, uow)))
        capabilities = GLOBAL_CAPABILITIES.union(getattr(registry, "extension_global_capabilities", ()),
                                                 extension_capabilities)
        changes = {"type": "object", "additionalProperties": False,
                   "properties": {**{key: _FIELDS[key] for key in _EDITABLE}, "scope": scope_schema(capabilities)},
                   "minProperties": 1}
        for name, properties in (
                ("agents_update", {"changes": changes}), ("agents_deactivate", {}),
                ("permissions_set", {"overrides": _FIELDS["tool_policy"]["properties"]["overrides"]}),
                ("plugins_enable", {"plugin": PLUGIN_GRANT_SCHEMA}),
                ("plugins_disable", {"plugin_id": {"type": "string"}})):
            properties = {**agent, **properties}
            registry.register(OperationDescriptor(
                name, {"type": "object", "properties": {**properties, "rationale": {"type": "string", "maxLength": 2000}},
                       "required": list(properties)},
                effect_kind="records", scope_kinds=frozenset({"project", "global"}),
                global_capability="manage_ecosystem_agents", resolve_namespace=self.mutation_namespace,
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

    def profile_view(self, row):
        value = json.loads(row["profile_json"])
        if row["status"] != "retired":
            return self._profile(value).to_dict()
        label = value.get("display_name") if isinstance(value, dict) else None
        return {"agent_id": row["agent_id"], "name": row["name"],
                "display_name": label if isinstance(label, str) and label else row["name"], "status": "retired",
                "profile_revision": row["revision"], "archival_record": True}

    def _tools(self, profile, role, connection):
        contract = contract_tools_in_effect(getattr(self.resolver, "extensions", None), profile, connection=connection)
        return effective_tool_policy(profile, role, self.resolver.registry, contract=contract)

    def read(self, operation, ctx, args, options, uow):
        connection, catalog = uow.connection, getattr(self.resolver, "catalog", None)
        if operation == "agent_config_get":
            if ctx.agent_id is None:
                raise DomainError("invalid_principal", "Self configuration requires an authenticated agent")
            config = self.resolver.resolve_agent_config(
                ctx.principal, project_id=args.get("project_id", ctx.project_id)).to_dict()
            # The briefing's own reads can be slow or fail, so it is not built where it would be thrown away.
            return {"effective_config": config, **({} if options.omit_work_briefing else {
                "work_briefing": self.resolver.briefing(ctx.principal, config)})}
        if operation in ("roles_list", "plugins_list"):
            group = operation.removesuffix("_list")
            rows = connection.execute("SELECT artifact_id,version,digest FROM artifacts WHERE kind=? "
                                      "ORDER BY artifact_id,version", (group[:-1],))
            return {group: [{"id": row["artifact_id"], "version": row["version"], "digest": row["digest"]}
                            for row in rows if group == "plugins" or row["artifact_id"] in roles.SUPPORTED_GLOBAL_ROLES]}
        if operation == "agents_icons_list":
            return {"icons": [{"id": icon, "label": label} for icon, label in AGENT_ICONS]}
        if operation == "roles_get":
            package = catalog.get("role", args["role"], connection=connection)
            return {"role": {**package.ref, "manifest": plain(package.manifest),
                             "brief": package.files[package.manifest["brief"]].decode()}}
        if operation == "agents_list":
            rows = connection.execute("SELECT * FROM agent_profiles WHERE (? OR status='active') ORDER BY name,agent_id",
                                      (bool(args.get("include_inactive")),))
            return {"agents": [self.profile_view(row) for row in rows]}
        identity = args.get("agent_id", ctx.agent_id)
        row = _stored(connection, identity)
        self._access(ctx, row)
        if operation == "agents_get":
            return {"agent": self.profile_view(row)}
        if row["status"] == "retired":
            raise DomainError("inactive_agent", "Retired archival records have no active permission configuration")
        profile = self._profile(row["profile_json"], stored=True)
        role = catalog.get("role", profile.data["role"], connection=connection)
        return {"agent_id": identity, "profile_revision": profile.revision,
                "overrides": plain(profile.data["tool_policy"]["overrides"]),
                "tools": self._tools(profile, role, connection)}

    def resolve_name(self, ctx, resource, uow):
        try:
            _, name = json.loads(resource.resource_id)
        except (ValueError, TypeError) as exc:
            raise DomainError("invalid_plan", "Invalid profile name expectation") from exc
        return uow.connection.execute("SELECT revision,agent_id FROM agent_profiles WHERE name=? AND status='active'",
                                      (name,)).fetchone()

    def resolve_file_target(self, resource):
        if resource.resource_type != "agent_bootstrap_files":
            raise DomainError("invalid_plan", "Not a registered agent bootstrap file")
        try:
            agent_id, leaf = json.loads(resource.resource_id)
            if leaf != "PLAN.md" or str(UUID(agent_id)) != agent_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise DomainError("invalid_plan", "Invalid initial agent document reference") from exc
        path = f"agents/{agent_id}/{leaf}"
        return RegisteredFileTarget(document_root(self.resolver.paths, None, path), path)

    def resolve_file_snapshot(self, ctx, resource, uow):
        digest = file_hash(self.resolve_file_target(resource).resolve())
        return None if digest is None else {"content_hash": digest}

    def prepare(self, operation, ctx, args, options, uow):
        identity = args["agent_id"]
        row = _stored(uow.connection, identity)
        self._access(ctx, row)
        self._require_owner(ctx, identity, uow)
        inactive = DomainError("inactive_agent", "Inactive profiles cannot be edited through active agent operations")
        if row["status"] != "active":
            raise inactive
        if options.expected_revision != row["revision"]:
            raise DomainError("revision_conflict", "Current profile revision is required",
                              current_revision=row["revision"])
        before = self._profile(row["profile_json"], stored=True)
        if before.data["status"] != "active":
            raise inactive
        values = before.to_dict()
        values["profile_revision"] += 1
        if operation == "agents_update":
            values.update(args["changes"])
        elif operation == "permissions_set":
            values["tool_policy"] = {"overrides": args["overrides"]}
        elif operation in ("plugins_enable", "plugins_disable"):
            added = [args["plugin"]] if operation == "plugins_enable" else []
            dropped = added[0]["id"] if added else args["plugin_id"]
            values["plugins"] = [item for item in values["plugins"] if item["id"] != dropped] + added
        else:
            self._retirement_ready(identity, uow)
            values["status"] = "inactive"
        profile = self._profile(values)
        self._validate_role(operation, profile)
        self._validate_roster(profile, uow)
        self._validate_worker_note_overrides(
            profile, before, self.resolver.packages_for_profile(profile, connection=uow.connection))
        if (before.scope != profile.scope
                and not set(profile.scope.global_capabilities) <= set(ctx.global_capabilities)):
            raise DomainError("forbidden", "A scope edit cannot exceed current authority")

        old, new, active = before.to_dict(), profile.to_dict(), profile.data["status"] == "active"
        workspace = str(agent_workspace(self.resolver.paths, identity))
        resource, expected = _ref("agent_profiles", identity), []
        expected.append(ExpectedTarget(resource, revision=before.revision))
        if old["name"] != new["name"]:
            name_ref = _ref("agent_names", canonical_bytes([NAMESPACE, new["name"]]).decode())
            if self.resolve_name(ctx, name_ref, uow):
                raise DomainError("duplicate_agent_name", "An active agent already uses this name in the selected scope")
            expected.append(ExpectedTarget(name_ref, exists=False))
        effective = None
        if active:
            snapshot = self.resolver._snapshot(Principal(identity, "agent"), None,
                                               proposed=(profile, {"workspace": workspace}))
            effective = self.resolver._compose(snapshot)
            expected += [ExpectedTarget(ResourceRef("documents", doc["id"], doc["project_id"], doc["namespace"]),
                                        revision=doc["revision"], content_hash=doc["content_hash"])
                         for doc in snapshot["documents"].values()]
        result = {"agent_id": identity, "profile_revision": profile.revision,
                  "overrides": new["tool_policy"]["overrides"],
                  "effective_config_id": effective.effective_config_id if effective else None}
        changes = [PreparedChange("record", resource, "replace_profile",
                                  {"profile": new, "workspace": workspace, "result": result})]
        principal, principal_ref = uow.repository("principals").get(identity), _ref("principals", identity)
        expected.append(ExpectedTarget(principal_ref, revision=principal["revision"] if principal else None,
                                       exists=principal is not None))
        changes.append(PreparedChange("record", principal_ref, "update_principal",
                                      {"display_name": new["display_name"], "active": active}))
        if not active:
            for credential in uow.repository("credentials").list(filters={"principal_id": identity}, limit=200):
                if credential["revoked_at"] is None:
                    credential_ref = _ref("credentials", credential["id"])
                    expected.append(ExpectedTarget(credential_ref, revision=credential["revision"]))
                    changes.append(PreparedChange("record", credential_ref, "revoke_credential",
                                                  {"revoked_at": utc_now()}))

        # Each part that is an operation of its own is decided by that operation's policy.
        effects = [("permissions_set", field, old[field], new[field]) for field in ("tool_policy", "role", "scope")
                   if old[field] != new[field] and (field, operation) != ("tool_policy", "permissions_set")]
        held, wanted = ({item["id"]: item for item in data["plugins"]} for data in (old, new))
        for plugin_id in sorted(held.keys() | wanted.keys()):
            child = "plugins_enable" if plugin_id in wanted else "plugins_disable"
            if held.get(plugin_id) != wanted.get(plugin_id) and child != operation:
                effects.append((child, "plugins." + plugin_id, held.get(plugin_id), wanted.get(plugin_id)))
        changes += [PreparedChange("record", resource, "profile_effect", {"field": field, "before": prior, "after": after},
                                   operation_name=child) for child, field, prior, after in effects]

        shown = PreviewResource("agent_profiles", identity, new["display_name"])
        fields = [FieldChange(key, old.get(key), value) for key, value in new.items() if old.get(key) != value]
        fields.append(FieldChange("effective_permissions", self._tools_before(before, uow),
                                  effective.to_dict()["tools"] if effective else None))
        if not active:
            fields.append(FieldChange("credentials", "active scoped credentials",
                                      "revoked; history and documents preserved"))
        preview = ChangePreview(
            f"{operation.replace('_', ' ').title()}: {new['display_name']}", args.get("rationale", ""),
            {"kind": "global", "project_ids": []}, (shown,), (StructuredPreview(shown, tuple(fields)),),
            ("Current database profile changes only when applied. Project preparation reconciles generated files without "
             "launching a session.",))
        return ChangeSet(operation, 1, ctx.principal_id, "global", args,
                         {"kind": "global", "project_ids": [], "agent_id": identity}, tuple(expected), tuple(changes),
                         preview, review_project_id=options.review_project_id or ctx.review_project_id,
                         proposer_agent_id=ctx.agent_id)

    def _tools_before(self, before, uow):
        """None when the old role no longer loads; the edit may be that agent's repair."""
        try:
            role = self.resolver.catalog.get("role", before.data["role"])
        except DomainError:
            return None
        return self._tools(before, role, uow.connection)

    def validate_targets(self, ctx, plan, uow):
        from qorqut.catalog.packages import content_hash, relative_path
        profile = self._profile(plan.changes[0].values["profile"])
        self._require_owner(ctx, profile.agent_id, uow)
        self._validate_role(plan.operation_name, profile)
        self._validate_roster(profile, uow)
        self.resolver.packages_for_profile(profile, connection=uow.connection)

        def conflict(problem):
            return DomainError("document_conflict", "Reviewed mandatory source " + problem)

        for target in plan.expected_targets:
            resource = target.resource
            if resource.resource_type != "documents" or not target.exists:
                continue
            project_id = resource.project_id
            row = uow.repository("documents", project_id=project_id).get(resource.resource_id, required=True)
            project = uow.repository("projects").get(project_id, required=True) if project_id else None
            base = document_root(self.resolver.paths, project, row["path"])
            path, real = base / relative_path(row["path"]), base.resolve()
            if (row["availability"] != "ready" or path.is_symlink() or not path.resolve().is_relative_to(real)
                    or not real.is_relative_to(self.resolver.paths.operations)):
                raise conflict("is no longer available at its registered path")
            try:
                digest = content_hash(safe_io.read_bytes(path))
            except OSError as exc:
                raise conflict("is no longer readable") from exc
            if digest.removeprefix("sha256:") != (target.content_hash or "").removeprefix("sha256:"):
                raise conflict("changed outside the canonical document path")

    @staticmethod
    def _retirement_ready(identity, uow):
        from qorqut_operations.tasks import CLOSED_STATES
        for project_id in sorted(active_project_ids(uow.connection)):
            rows = uow.connection.execute(
                "SELECT t.id,t.status FROM tasks t WHERE t.project_id=? AND t.archived=0 AND EXISTS (SELECT 1 FROM "
                "relationships e WHERE e.project_id=t.project_id AND e.from_type='task' AND e.from_id=t.id AND "
                "e.role='assigned_to' AND e.to_type='agent' AND e.to_id=?)", (project_id, identity))
            open_tasks = [row["id"] for row in rows if row["status"] not in CLOSED_STATES]
            if open_tasks:
                raise DomainError("agent_has_open_tasks",
                                  "Reassign or complete outstanding tasks before retiring this agent",
                                  details={"project_id": project_id, "task_ids": open_tasks})

    def apply(self, ctx, plan, uow):
        change = plan.changes[0]
        profile = self._profile(change.values["profile"])
        identity, status = profile.agent_id, profile.data["status"]
        self._require_owner(ctx, identity, uow)
        self._validate_roster(profile, uow)
        revisions = {target.resource: target.revision for target in plan.expected_targets}

        def update(action, table):
            for item in plan.changes:
                if item.action == action:
                    uow.repository(table).update(item.resource.resource_id, plain(item.values),
                                                 expected_revision=revisions[item.resource])

        update("update_principal", "principals")
        if change.action != "replace_profile":
            raise DomainError("invalid_plan", "Unexpected profile application action")
        if status != "active":
            self._retirement_ready(identity, uow)
        uow.repository("agent_profiles").update(
            identity, {"name": profile.data["name"], "status": status, "profile_json": profile.to_dict()},
            expected_revision=profile.revision - 1)
        update("revoke_credential", "credentials")
        return plain(change.values["result"])
