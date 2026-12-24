"""Expert-session MCP caller policy: owner reads and one class-identity message to Ordubashy.

Reads act with the installation owner's own human identity. The sole write, agents_message_send, acts as the
Expert class and delivers only to the configured Ordubashy. The session and class come from trusted credential
metadata. No agent profile, registration, watcher or Expert inbox is created.
"""

from qorqut_operations.contracts import DomainError

from qorqut.expert_agents.access import EXPERT_SEND, catalog_for, coordinator_principal
from qorqut.expert_agents.identity import ensure


class ExpertSessionCaller:
    scope = "expert-session"

    def __init__(self, runtime, authentication, *, session_lookup=None, class_lookup=None):
        # The session store and the class loader are injected by whoever composes the route; the defaults import
        # those modules lazily, inside the functions.
        self.runtime, self.authentication = runtime, authentication
        self.session_lookup = session_lookup or self._stored_session
        self.class_lookup = class_lookup or self._loaded_class

    def authenticate(self, authorization):
        actor = self.authentication.expert_session(authorization)
        self._require(actor)
        return actor

    def identity(self, actor):
        return (actor.principal.id, actor.credential_id, actor.expert_session_id, actor.expert_class_id)

    def catalog(self, actor):
        return catalog_for(self._require(actor), self.runtime.application, self.runtime.resolver)

    @staticmethod
    def exposes(descriptor):
        # The transport's own exposure gate; the per-class catalog is enforced where the actor is known
        # (``invocation_context``), because this hook receives no actor.
        return descriptor.effect_kind == "read" or descriptor.name == EXPERT_SEND

    def inventory(self, actor):
        rows = []
        for name in sorted(self.catalog(actor).names):
            try:
                descriptor = self.runtime.registry.get(name)
            except DomainError:
                continue
            rows.append({"canonical_operation": name, "exposed_aliases": [],
                "input_schema_version": descriptor.version, "plugin_requirement": None,
                "effective_mode": "allow", "supports_signoff": descriptor.supports_signoff,
                "source": {"kind": "expert_session"}, "available": True})
        return rows

    def check_operation(self, canonical_name):
        try:
            descriptor = self.runtime.registry.get(canonical_name)
        except DomainError:
            raise DomainError("forbidden", "This operation is not a read available to expert sessions") from None
        if descriptor.effect_kind != "read" and descriptor.name != EXPERT_SEND:
            raise DomainError("forbidden", "This operation is not a read available to expert sessions")

    def validate_arguments(self, actor, canonical_name, args):
        if canonical_name != EXPERT_SEND:
            return
        self._require(actor)
        coordinator = coordinator_principal(self.runtime.application)
        if coordinator is None:
            raise DomainError("not_found", "Ordubashy is not configured")
        if args.get("to_agent_id") not in (None, coordinator.id):
            raise DomainError("forbidden", "Experts may message only Ordubashy")
        if args.get("scope") not in (None, "global") or args.get("relay") is not None:
            raise DomainError("forbidden", "Expert messages must be direct and global")
        args["to_agent_id"] = coordinator.id
        if isinstance(args.get("message"), str) and args["message"].strip():
            args["message"] = f"Expert class: {actor.expert_class_id}\n\n" + args["message"]

    def validate_options(self, actor, canonical_name, options):
        # Any non-archived project the owner may act in is selectable for a Project read; the application
        # refuses one outside the context's reach.
        if canonical_name == EXPERT_SEND and (options.project_id is not None or options.review_project_id is not None):
            raise DomainError("forbidden", "Expert messages must be global")

    def invocation_context(self, actor, *, canonical_name, options):
        if canonical_name not in self.catalog(actor).names:
            raise DomainError("forbidden", "This operation is not in the session's read catalog")
        if canonical_name == EXPERT_SEND:
            with self.runtime.database.transaction() as uow:
                class_def = self._require(actor)
                principal = ensure(class_def, uow)
                return self.runtime.policy.context_for(principal.id, project_id=None,
                                                       review_project_id=None, uow=uow, source="mcp")
        with self.runtime.database.read() as uow:
            self._require(actor)
            return self.runtime.policy.context_for(actor.principal.id, project_id=None,
                                                   review_project_id=None, uow=uow, source="mcp")

    def check_batch(self, actor):
        raise DomainError("policy_denied", "Batch execution is not allowed for expert sessions")

    def _require(self, actor):
        row = self.session_lookup(actor.expert_session_id)
        if row is None or row.get("archived") or row.get("class") != actor.expert_class_id:
            raise DomainError("forbidden", "The expert session is unavailable or archived")
        try:
            return self.class_lookup(actor.expert_class_id)
        except DomainError:
            raise DomainError("forbidden", "The expert session's class is unavailable") from None

    def _stored_session(self, session_id):
        from qorqut.expert_agents.store import SessionStore
        try:
            return SessionStore(self.runtime.paths.expert_agents).get(session_id)
        except DomainError:
            return None

    def _loaded_class(self, class_id):
        from qorqut.expert_agents import classes
        return classes.get(self.runtime.paths.expert_agents, class_id)
