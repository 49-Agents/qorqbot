"""Expert-session MCP caller policy: the class's computed read catalog over the owner's Global context.

Requests act with the installation owner's own human identity and only ever read. The session and its class
come only from trusted credential metadata. This adapter never creates an agent profile, inbox, watcher,
delivery row or read mark; it enforces the class's catalog, the archived-session check and the read-only
boundary.
"""

from qorqut_operations.contracts import DomainError

from qorqut.expert_agents.access import catalog_for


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
        return descriptor.effect_kind == "read"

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
        if descriptor.effect_kind != "read":
            raise DomainError("forbidden", "This operation is not a read available to expert sessions")

    def validate_arguments(self, actor, canonical_name, args):
        pass

    def validate_options(self, actor, canonical_name, options):
        # Any non-archived project the owner may act in is selectable for a Project read; the application
        # refuses one outside the context's reach.
        pass

    def invocation_context(self, actor, *, canonical_name, options):
        if canonical_name not in self.catalog(actor).names:
            raise DomainError("forbidden", "This operation is not in the session's read catalog")
        with self.runtime.database.read() as uow:
            self._require(actor)
            return self.runtime.policy.context_for(actor.principal.id, project_id=None,
                                                   review_project_id=None, uow=uow, source="mcp")

    def check_batch(self, actor):
        raise DomainError("policy_denied", "Batch execution is not allowed for expert sessions")

    def _require(self, actor):
        row = self.session_lookup(actor.expert_session_id)
        if row is None or row.get("archived"):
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