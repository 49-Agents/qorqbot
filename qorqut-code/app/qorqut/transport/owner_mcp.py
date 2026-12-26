from dataclasses import replace

from qorqut import owner_sessions
from qorqut_operations.application.batches import NAME as BATCH_NAME
from qorqut_operations.contracts import DomainError
from qorqut_operations.project_lifecycle import owner_may_act


def known_operations(registry, names):
    for name in sorted(names):
        try:
            yield name, registry.get(name)
        except DomainError:
            continue


def inventory_row(name, descriptor, supports_signoff, kind, mode="allow"):
    return {"canonical_operation": name, "exposed_aliases": [], "input_schema_version": descriptor.version,
            "plugin_requirement": None, "effective_mode": mode, "supports_signoff": supports_signoff,
            "source": {"kind": kind}, "available": True}


class OwnerSessionCaller:
    scope = "owner-session"

    def __init__(self, runtime, authentication):
        self.runtime, self.authentication = runtime, authentication

    def authenticate(self, authorization):
        actor = self.authentication.owner_session(authorization)
        with self.runtime.database.read() as uow:
            self._require_project(actor, uow)
        return actor

    def _require_project(self, actor, uow):
        project = uow.repository("projects").get(actor.project_id)
        if project is None or project["archived_at"]:
            raise DomainError("forbidden", "The owner-session project is unavailable or archived")
        if not owner_sessions.enabled(project["config_json"]):
            raise DomainError("forbidden", "Owner sessions are not enabled for this project")
        if not owner_may_act(uow.connection, actor.principal.id, actor.project_id):
            raise DomainError("forbidden", "The installation owner cannot act in the owner-session project")

    def identity(self, actor):
        return actor.principal.id, actor.credential_id, actor.project_id

    @staticmethod
    def exposes(descriptor):
        return getattr(descriptor, "owner_session", False) or (
            not descriptor.owner_only and "mcp" in descriptor.exposure)

    def inventory(self, actor):
        return [inventory_row(name, descriptor, descriptor.metadata.supports_signoff, "owner_session")
                for name, descriptor in known_operations(self.runtime.registry, owner_sessions.CATALOG)
                if self.exposes(descriptor)]

    def check_operation(self, canonical_name):
        if canonical_name not in owner_sessions.CATALOG:
            raise DomainError("forbidden", "This operation is not in the owner-session catalog")

    def validate_arguments(self, actor, canonical_name, args):
        # Some readers take Global as an argument even when their context is bound to a project.
        if args.get("scope") == "global":
            raise DomainError("forbidden", "Owner sessions cannot select Global operational scope")

    def validate_options(self, actor, canonical_name, options):
        if not {options.project_id, options.review_project_id} <= {None, actor.project_id}:
            raise DomainError("forbidden", "Owner sessions are bound to their configured project")

    def invocation_context(self, actor, *, canonical_name, options):
        project_id = actor.project_id
        with self.runtime.database.read() as uow:
            self._require_project(actor, uow)
            context = self.runtime.policy.context_for(
                actor.principal.id, project_id=project_id, review_project_id=project_id, uow=uow, source="mcp")
        # The owner belongs to other projects too; nested references must stay inside this one.
        return replace(context, allowed_project_ids=frozenset({project_id}), owner_session_project_id=project_id)

    def check_batch(self, actor):
        if BATCH_NAME not in owner_sessions.CATALOG:
            raise DomainError("policy_denied", "Batch execution is not allowed for owner sessions")
        return actor
