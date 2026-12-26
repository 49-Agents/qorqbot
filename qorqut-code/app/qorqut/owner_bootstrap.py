from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut.agents.global_scope import reaches_project
from qorqut.composition.locations import project_code, project_root
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.application.plans import schema
from qorqut_context.integration.reading.text import TRUNCATED

NAME = "owner_session_bootstrap"
MAX_CHARACTERS = 40000
MAX_INDEX_ITEMS = 50
GUIDANCE = (
    instruction_text('owner-bootstrap-deeper-context-is-fetched-on-demand-start'),
    instruction_text('owner-bootstrap-project-direction-belongs-to-the-owner-with'),
    instruction_text('owner-bootstrap-direct-coordination-uses-agents-message-recipients-agents'),
    instruction_text('owner-bootstrap-no-autonomous-work-loop-is-started-and'),
    instruction_text('owner-bootstrap-a-specific-owner-instruction-for-example-create'),
)
OWNER_FALLBACK = "the installation owner"


class OwnerSessionBootstrap:
    def __init__(self, documents, paths, context_home=None, context_status=None):
        self.documents, self.paths = documents, paths
        # context_home(project_id) -> Markdown or None; context_status() -> {"status", "revision", "reason"}
        self.context_home, self.context_status = context_home, context_status

    def register(self, registry):
        registry.register(OperationDescriptor(
            NAME, schema(), effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"project"}),
            exposure=frozenset({"mcp"}), read=lambda ctx, arguments, options, uow: self.read(ctx, uow),
            description=instruction_text('owner-bootstrap-orientation-for-an-owner-directed-code-session')))
        return self

    def read(self, ctx, uow):
        project = uow.repository("projects").get(ctx.project_id, required=True)
        missing = []
        engineering = self._engineering(project, missing)
        briefs = self._home_brief(project, missing)
        coordination = self._coordination(project, uow)
        principal = uow.repository("principals").get(ctx.principal_id)
        owner = OWNER_FALLBACK
        if principal and principal["display_name"].strip():
            owner = f"{principal['display_name']}, the installation owner"
        return {
            "project": {key: project[key] for key in ("id", "slug", "name", "revision")},
            "engineering": engineering, "briefs": briefs,
            "context_index": self._index(ctx, uow, missing),
            "coordination": coordination,
            "guidance": [
                f"Selected project: {project['name']} ({project['slug']}, {project['id']})."
                f" Every operation in this session is bound to it and acts as {owner}.",
                self._peer_line(), *GUIDANCE],
            "missing": missing,
            "character_count": sum(len(brief["text"]) for brief in briefs),
            "character_limit": MAX_CHARACTERS}

    @staticmethod
    def _peer_line():
        return ("This project's work is carried out by the global agents when the owner directs it; do not assign it to"
                " any other agent without the owner's instruction. This session remains the owner's own code session.")

    @staticmethod
    def _coordination(project, uow):
        from qorqut.management.identity import configured_ordubashy

        identity = configured_ordubashy(uow)
        principal = uow.repository("principals").get(identity) if identity else None
        reason = None
        # global access is derived: every active project, without a membership row
        if not (principal and principal["active"] and reaches_project(uow.connection, identity, project["id"])):
            reason = "inactive_or_out_of_scope" if identity else "not_configured"
            identity = principal = None
        return {"coordinator_id": identity, "coordinator_name": principal["display_name"] if principal else None,
                "available": reason is None, "reason": reason,
                "operations": {"recipients": "agents_message_recipients", "send": "agents_message_send",
                               "history": "agents_messages_list", "create_task": "tasks_create",
                               "assign_task": "tasks_assign"}}

    def _engineering(self, project, missing):
        config = project["config_json"]
        config = plain(config) if isinstance(config, dict) else {}
        authority = plain(config.get("engineering") or {})
        repositories = plain(config.get("code") or [])
        if not authority:
            missing.append({"source": "engineering.authority", "reason": "unconfigured",
                            "detail": "No engineering authority is registered for this project"})
        if not repositories:
            missing.append({"source": "engineering.repositories", "reason": "none_registered",
                            "detail": "No code repositories are registered in the project configuration"})
        code = project_code(self.paths, project)
        return {"code_root": str(code) if code.is_dir() else None,
                "workspace": str(project_root(self.paths, project)),
                "authority": authority, "repositories": repositories,
                "note": "Owner/Ordubashy-managed; absent targets are unconfigured. No credential values are"
                        " included here; read Settings variable names through the ordinary operations."}

    def _home_brief(self, project, missing):
        if self.context_home is None:
            missing.append({"source": "context_home", "reason": "not_configured",
                            "detail": "No published Context provider is configured for this session"})
            return []
        state = self.context_status() if self.context_status is not None else None
        if state is not None and state.get("status") != "ready":
            missing.append({"source": "context_home", "reason": state.get("status"), "detail": (
                state.get("reason") or {}).get("message") or "The shared published Context is not readable"})
        text = (self.context_home(project["id"]) or "").strip()
        if not text:
            missing.append({"source": "context_home", "reason": "unavailable",
                            "detail": "The published Context provider returned no text"})
            return []
        truncated = text.endswith(TRUNCATED.strip()) or len(text) > MAX_CHARACTERS
        text = text[:MAX_CHARACTERS]
        return [{"key": "context_home", "source": "context:published", "characters": len(text),
                 "truncated": truncated, "text": text}]

    def _index(self, ctx, uow, missing):
        library = self.documents.library
        try:
            selected = library.select(ctx, {"scope": "project"}, uow)
        except DomainError as error:
            missing.append({"source": "context_index", "reason": error.code, "detail": error.message})
            return {"items": [], "total": 0, "truncated": False, "projection": "registered_metadata"}
        items = []
        for row in selected[:MAX_INDEX_ITEMS]:
            summary = library.summary(row)
            items.append({**{key: summary[key] for key in
                             ("id", "title", "kind", "revision", "content_hash", "availability")},
                          "updated_at": row["updated_at"]})
        if not selected:
            missing.append({"source": "context_index", "reason": "no_documents",
                            "detail": "This project has no authored context documents yet"})
        return {"items": items, "total": len(selected), "truncated": len(selected) > len(items),
                "projection": "registered_metadata"}
