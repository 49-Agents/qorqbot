from qorqut.expert_agents.access import EXPERT_SEND, catalog_for, coordinator_principal, group_grant, is_extension_tool
from qorqut.expert_agents.identity import ensure
from qorqut_operations.contracts import DomainError

from .owner_mcp import inventory_row, known_operations


class ExpertSessionCaller:
    """Reads act as the installation owner; its message and its groups' tools act as the class, Global only."""

    scope = "expert-session"

    def __init__(self, runtime, authentication, *, session_lookup=None, class_lookup=None):
        self.runtime, self.authentication = runtime, authentication
        self.session_lookup = session_lookup or self._stored_session
        self.class_lookup = class_lookup or self._loaded_class

    def _stored_session(self, session_id):
        from qorqut.expert_agents.store import SessionStore
        try:
            return SessionStore(self.runtime.paths.expert_agents).get(session_id)
        except DomainError:
            return None

    def _loaded_class(self, class_id):
        from qorqut.expert_agents import classes
        return classes.get(self.runtime.paths.expert_agents, class_id)

    def _class(self, actor):
        session = self.session_lookup(actor.expert_session_id)
        if session is None or session.get("archived") or session.get("class") != actor.expert_class_id:
            raise DomainError("forbidden", "The expert session is unavailable or archived")
        try:
            return self.class_lookup(actor.expert_class_id)
        except DomainError:
            raise DomainError("forbidden", "The expert session's class is unavailable") from None

    def _grant(self, class_def):
        """``.tools`` maps each tool to its granted mode."""
        return group_grant(class_def, self.runtime.database, self.runtime.registry, self.runtime.resolver)

    def authenticate(self, authorization):
        actor = self.authentication.expert_session(authorization)
        self._class(actor)
        return actor

    def identity(self, actor):
        return actor.principal.id, actor.credential_id, actor.expert_session_id, actor.expert_class_id

    def catalog(self, actor, *, grant=None):
        return catalog_for(self._class(actor), self.runtime.application, self.runtime.resolver, grant=grant)

    def exposes(self, descriptor):
        # No actor is known here; ``invocation_context`` enforces the class's own catalog.
        extensions = getattr(self.runtime.resolver, "extensions", None)
        return (descriptor.effect_kind == "read" or descriptor.name == EXPERT_SEND
                or is_extension_tool(self.runtime.registry, extensions, descriptor.name))

    def inventory(self, actor):
        grant = self._grant(self._class(actor))
        return [inventory_row(name, descriptor, descriptor.supports_signoff, "expert_session", grant.tools.get(name, "allow"))
                for name, descriptor in known_operations(self.runtime.registry, self.catalog(actor, grant=grant).names)]

    def check_operation(self, canonical_name):
        if not any(self.exposes(descriptor) for _, descriptor in known_operations(self.runtime.registry, [canonical_name])):
            raise DomainError("forbidden", "This operation is not available to expert sessions")

    def validate_arguments(self, actor, canonical_name, args):
        """Completes the message in place."""
        if canonical_name != EXPERT_SEND:
            return
        self._class(actor)
        coordinator = coordinator_principal(self.runtime.application)
        if coordinator is None:
            raise DomainError("not_found", "Ordubashy is not configured")
        if args.get("to_agent_id") not in (None, coordinator.id):
            raise DomainError("forbidden", "Experts may message only Ordubashy")
        if args.get("relay") is not None or args.get("scope") not in (None, "global"):
            raise DomainError("forbidden", "Expert messages must be direct and global")
        args["to_agent_id"], message = coordinator.id, args.get("message")
        if isinstance(message, str) and message.strip():
            args["message"] = f"Expert class: {actor.expert_class_id}\n\n{message}"

    def validate_options(self, actor, canonical_name, options):
        if options.project_id is None and options.review_project_id is None:
            return
        if canonical_name == EXPERT_SEND:
            raise DomainError("forbidden", "Expert messages must be global")
        if canonical_name in self._grant(self._class(actor)).tools:
            raise DomainError("forbidden", "A tool of an installed extension is called without a project")

    def invocation_context(self, actor, *, canonical_name, options):
        class_def = self._class(actor)
        grant = self._grant(class_def)
        if canonical_name not in self.catalog(actor, grant=grant).names:
            raise DomainError("forbidden", "This operation is not in the session's catalog")
        as_class = canonical_name == EXPERT_SEND or canonical_name in grant.tools
        database = self.runtime.database
        with (database.transaction() if as_class else database.read()) as uow:
            principal = ensure(class_def, uow) if as_class else actor.principal
            return self.runtime.policy.context_for(
                principal.id, project_id=None, review_project_id=None, uow=uow, source="mcp")

    def check_batch(self, actor):
        raise DomainError("policy_denied", "Batch execution is not allowed for expert sessions")
