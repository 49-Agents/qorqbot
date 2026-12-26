from __future__ import annotations

from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.project_lifecycle import owner_may_act

from qorqut import owner_sessions
from qorqut.agents import engineering

UPDATE, PATCH = "project_config_update", "project_config_patch"


def refuse_browser():
    raise DomainError("validation_error", "Project browser settings are not supported; agents use their own configured browsers")


class HostSettings:
    """The ``SettingsHost``: who may change a project's settings and the sections only the host may write."""

    def require_patch_authority(self, ctx, uow):
        if not ctx.project_id:
            raise DomainError("scope_required", "Select a project to manage its settings")
        if not (engineering.has_ordubashy_settings_authority(ctx, uow) or ctx.principal_kind == "human"
                and owner_may_act(uow.connection, ctx.principal_id, ctx.project_id)):
            raise DomainError("forbidden", "Project settings require its owner or scoped Ordubashy")

    def prepare(self, ctx, value, before_config, args, operation, uow):
        """Changes ``value``, the proposed configuration, in place."""
        changes = args.get("changes") if operation == PATCH else None
        cleared = {key for key, item in plain(changes).items() if item is None} if isinstance(changes, dict) else ()
        # First, so that an explicit null of a protected section is refused before the others normalize it away.
        owner_sessions.protect_owner_session_configuration(
            value, before_config, owner_session=ctx.owner_session_project_id is not None, explicit_deletions=cleared)
        engineering.prepare_authority(value, before_config, principal_kind=ctx.principal_kind,
                                      delegated=engineering.has_ordubashy_settings_authority(ctx, uow))
        owner_sessions.prepare_owner_sessions(value, before_config, principal_kind=ctx.principal_kind)
        # A ``browser`` section an older installation stored is inert: kept as it was, never set or changed.
        stored = before_config.get("browser")
        if value.get("browser") is not None:
            if value["browser"] != stored:
                refuse_browser()
        elif stored is not None:
            value["browser"] = stored
        else:
            value.pop("browser", None)

    def validate_targets(self, ctx, plan, uow):
        operation = plan.operation_name
        if operation == PATCH:
            self.require_patch_authority(ctx, uow)
        if operation not in (UPDATE, PATCH):
            return
        before = uow.repository("projects").get(ctx.project_id, required=True)["config_json"]
        proposed = next(change.values["config_json"] for change in plan.changes if change.resource.resource_type == "projects")
        # Compared frozen: lists are tuples in a plan, so a section that holds a list always counts as changed.
        if (ctx.principal_kind != "human" and "engineering" in proposed
                and proposed["engineering"] != before.get("engineering", {})
                and not engineering.has_ordubashy_settings_authority(ctx, uow)):
            raise DomainError("forbidden", "Protected project settings require current owner or Ordubashy authority")
        proposed = plain(proposed)
        owner_sessions.protect_owner_session_configuration(proposed, before, owner_session=ctx.owner_session_project_id is not None)
        if proposed.get("browser") != before.get("browser"):
            refuse_browser()
