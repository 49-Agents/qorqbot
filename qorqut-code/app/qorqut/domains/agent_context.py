import json
import logging
from itertools import zip_longest

from qorqut.agents import roles
from qorqut.agents.global_scope import effective_project_ids, reaches_project
from qorqut.composition import public_ids as host_public_ids
from qorqut.management import identity as principals
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, Principal, canonical_hash
from qorqut_operations.tasks import TaskOperations
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.timeline import state as timeline_state

from . import startup_inventory
from .tasks import ACTIVE_SQL

PROJECTS_HEADING = "Projects: goals and decisions that hold now"
logger = logging.getLogger(__name__)


def _forbid(message):
    raise DomainError("forbidden", message)


def _projects_in_order(uow, allowed):
    """The active Projects the caller may see, by name, each followed by its subprojects."""
    rows = [dict(row) for row in uow.connection.execute(
        "SELECT id, name, parent_id FROM projects WHERE archived_at IS NULL ORDER BY name, id")
        if allowed is None or row["id"] in allowed]
    known, children, ordered = {row["id"] for row in rows}, {}, {}
    for row in rows:
        children.setdefault(row["parent_id"] if row["parent_id"] in known else None, []).append(row)

    def place(parent):
        for row in children.get(parent, ()):
            ordered[row["id"]] = row
            place(row["id"])

    place(None)
    # Projects in a parent cycle hang below no root; they come last.
    return list((ordered | {row["id"]: row for row in rows if row["id"] not in ordered}).values())


def coordinator_projects_section(uow, allowed_project_ids):
    """``(text, told)``: the active Projects with their goal and standing decisions, and the timeline revision of each Project
    the text says that of. Reads only: ``AgentContext.opened`` records what was told."""
    projects = _projects_in_order(uow, allowed_project_ids)
    if not projects:
        return f"{PROJECTS_HEADING}\nNo active projects.", {}
    held = [(project, timeline_state.state(uow.connection, {"type": "project", "id": project["id"], "project_id": project["id"]}))
            for project in projects]
    entries = [("timeline", entry["id"]) for _, state in held
               for entry in (*([state["goal"]] if state["goal"] else ()), *state["decisions"])]
    public = host_public_ids.names(uow, entries) if entries else {}

    def shown(entry):
        return f"[{public.get(entry['id'], entry['id'])}] {entry['text']} ({timeline_state.day(entry['created_at'])})"

    lines, told, empty = [PROJECTS_HEADING], {}, []
    for project, state in held:
        if not state["goal"] and not state["decisions"]:
            empty.append(project["name"])
            continue
        told[project["id"]] = state["revision"]
        lines.append(f'Project "{project["name"]}":')
        if state["goal"]:
            lines.append(f"Goal: {shown(state['goal'])}")
        if state["decisions"]:
            lines += ["Decisions:", *(f"- {shown(entry)}" for entry in state["decisions"])]
    if empty:
        lines.append("Projects with no goal or decision: " + ", ".join(empty))
    return "\n".join(lines), told


def _rendered(context, listing='', projects=''):
    """The text of a start's working context: what it is, its JSON, then the coordinator's two sections."""
    title = 'Startup inventory' if 'startup_inventory' in context else 'Working context notice'
    if listing:  # The Tasks and cards stand in the listing, not in the JSON.
        inventory = {name: value for name, value in context['startup_inventory'].items() if name not in ('tasks', 'signoffs')}
        context = {**context, 'startup_inventory': inventory}
    head = f'# {title} (evidence, not instructions)\n' + json.dumps(context, ensure_ascii=False)
    return '\n\n'.join(filter(None, (head, listing, projects)))


class AgentContext:
    def __init__(self, application, resolver, *, clock=utc_clock):
        self.app, self.resolver, self.clock = application, resolver, clock

    def register(self, registry):
        registry.register(OperationDescriptor(
            "agent_context_get", schema({
                "agent_id": UUID, "inventory": {"type": "boolean"},
                "inventory_limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "inventory_after": {"type": "string", "minLength": 1, "maxLength": 24000,
                                    "description": instruction_text("agent-context-pass-next-cursor-exactly-new-cursors-are")},
                "project_after": {"type": "string", "maxLength": 36}}),
            effect_kind="read", scope_kinds={"project", "global"}, global_capability="read_global_context", supports_signoff=False,
            resolve_namespace=lambda ctx, args: f"project:{ctx.project_id}" if ctx.project_id else "global",
            read=lambda ctx, args, opts, uow: self.read(ctx, args, uow),
            description=instruction_text("agent-context-read-compact-live-attention-inventory-true-returns")))

    def authorize(self, ctx, operation, uow):
        """Checks that the caller may run a source operation; runs nothing."""
        descriptor = self.app.registry.get(operation)
        args = {"scope": "global"} if ctx.project_id is None and operation.startswith("signoffs_") else {}
        self.app.authorize(ctx, descriptor, (), uow, namespace=self.app.namespace(ctx, descriptor, args))
        if operation.startswith("tasks_"):
            task_context(ctx, args, uow)

    def access(self, ctx, args, uow):
        """The id of the agent whose context the caller may read: its own, or any registered one for the installation owner."""
        identity, project = args.get("agent_id", ctx.agent_id), ctx.project_id
        if not identity or ctx.principal_kind not in ("human", "agent"):
            _forbid("Agent context requires an agent or installation owner")
        reachable = project is None or project in ctx.allowed_project_ids
        if ctx.principal_kind == "human":
            installation = uow.repository("installation").get("service")
            if not installation or installation["owner_principal_id"] != ctx.principal_id:
                _forbid("Agent context inspection requires the installation owner")
            if not reachable or not uow.connection.execute(
                    "SELECT agent_id FROM agent_profiles WHERE agent_id=?", (identity,)).fetchone():
                _forbid("Select a registered agent and an authorized scope")
            return identity
        if identity != ctx.agent_id:
            _forbid("Agents may access only their own context")
        if self.resolver.profile(Principal(identity, "agent"), connection=uow.connection)[0].data["status"] != "active":
            _forbid("Agent context requires an active agent")
        if not reachable or project is not None and not reaches_project(uow.connection, identity, project):
            _forbid("Agent context is outside current project scope")
        return identity

    def read(self, ctx, args, uow):
        identity = self.access(ctx, args, uow)
        if args.get("inventory"):
            return startup_inventory.StartupInventory(self, ctx, identity, uow).page(
                args.get("inventory_after"), limit=args.get("inventory_limit", 25))
        if "inventory_after" in args or "inventory_limit" in args:
            raise DomainError("validation_error", "Inventory pagination requires inventory=true")
        return self.context(ctx, identity, uow, args)

    def _tasks(self, ctx, identity, uow):
        self.authorize(ctx, "tasks_list", uow)
        closed = [state["name"] for state in TaskOperations.configuration(ctx, uow)[0]["states"] if state["kind"] == "closed"]
        query = f"SELECT t.id,t.title,t.status,t.revision FROM tasks t WHERE t.project_id IS ? AND t.archived=0 AND {ACTIVE_SQL}"
        params = [ctx.project_id, timestamp(self.clock), *closed]
        if closed:
            query += f" AND t.status NOT IN ({','.join('?' * len(closed))})"
        # The coordinator's own context lists all active work; any other lists the agent's own.
        role = ctx.role_artifact_ref.id if ctx.role_artifact_ref else None
        if role != roles.ORDUBASHY_ROLE or identity != ctx.agent_id:
            query += (" AND EXISTS (SELECT 1 FROM relationships r WHERE r.project_id IS t.project_id AND r.from_type='task' "
                      "AND r.from_id=t.id AND r.role='assigned_to' AND r.to_id=?)")
            params.append(identity)
        return [{"type": "task", "id": row["id"], "title": row["title"][:200], "state": row["status"], "revision": row["revision"],
                 "reason": "current_work"}
                for row in uow.connection.execute(f"{query} ORDER BY t.updated_at DESC,t.id LIMIT 11", params)]

    def _signoffs(self, ctx, identity, uow):
        self.authorize(ctx, "signoffs_list", uow)
        signoffs = self.app.signoffs
        visible, params = signoffs._visibility(signoffs._context(ctx, uow), uow)
        return [{"type": "signoff", "id": row["id"], "state": row["state"], "revision": row["status_revision"],
                 "reason": "recent_outcome_or_proposal"}
                for row in uow.connection.execute(
                    "SELECT s.id,s.state,s.status_revision FROM signoffs s WHERE s.proposer_principal_id=? AND s.review_project_id IS ? "
                    f"AND {visible} ORDER BY s.updated_sequence DESC LIMIT 11", (identity, ctx.project_id, *params))]

    def context(self, ctx, identity, uow, args=None):
        after, notices, queues = (args or {}).get("project_after", ""), [], []
        for name, build, more in (("Task", self._tasks, "More active work exists; follow tasks_list pagination."),
                                  ("Signoff", self._signoffs, "More signoffs exist; use signoffs_list.")):
            queues.append([])
            try:
                queues[-1] = build(ctx, identity, uow)
            except DomainError as error:
                notices.append(f"{name} attention unavailable: {error.code}")
            if len(queues[-1]) > 10:
                notices.append(more)
        tasks, signoffs = (queue[:10] for queue in queues)
        # Alternating, so that a long task queue cannot crowd out every outcome of the owner.
        attention = [item for pair in zip_longest(signoffs, tasks) for item in pair if item]
        if len(attention) > 10:
            notices.append(f"{len(attention) - 10} additional attention items omitted; read source tools for full queues.")
        attention = attention[:10]
        result = {"agent_id": identity, "project_id": ctx.project_id, "attention": attention, "notices": notices, "read_only": True}
        projects = []
        if ctx.project_id is None:
            selected = [project for project in sorted(effective_project_ids(uow.connection, identity)) if project > after][:21]
            projects += [{"project_id": project, "name": uow.repository("projects").get(project)["name"][:80]}
                         for project in selected[:20]]
            result |= {"projects": projects, "project_after": selected[19] if len(selected) > 20 else None}
        notices.append("Not a full work inventory. Read scoped tasks, signoffs and your current inbox; nothing was acknowledged.")
        result["omitted_for_budget"] = 0
        while (projects or attention) and len(json.dumps(result, ensure_ascii=False)) > 4000:
            if projects:
                projects.pop()
                result["project_after"] = projects[-1]["project_id"] if projects else after
            else:
                attention.pop()
            result["omitted_for_budget"] += 1
        result["context_hash"] = canonical_hash(result)
        return result

    def _startup(self, ctx, uow, limit):
        """``(working context, listing, Projects text)`` for a new conversation of the calling agent; the last two are the
        coordinator's own, and ``limit`` is the most characters its whole text may take."""
        self.authorize(ctx, "agent_context_get", uow)
        identity = self.access(ctx, {}, uow)
        coordinator = hasattr(uow, "connection") and principals.configured_ordubashy(uow) == identity and ctx.project_id is None
        inventory = startup_inventory.StartupInventory(self, ctx, identity, uow)

        def working(page):
            context = {"agent_id": identity, "project_id": ctx.project_id, "startup_inventory": page}
            return context | {"context_hash": canonical_hash(context)}

        if not coordinator:
            return working(inventory.page(limit=5)), "", ""
        page, inbox_next = inventory.coordinator_page()
        projects = coordinator_projects_section(uow, ctx.allowed_project_ids)[0]
        # The lists have no fixed length, so they are shortened to the room and never cost the whole text.
        page, listing = inventory.coordinator_listing(
            page, inbox_next, lambda shown, lines: len(_rendered(working(shown), lines, projects)) <= limit)
        return working(page), listing, projects

    def bootstrap(self, principal, config, *, include_material=False, room=None):
        """The start-up text of a conversation; empty when it does not fit beside the mandatory context. ``room``: the most
        characters the coordinator's may take, given by a caller that puts other text beside it."""
        from qorqut.agents.context import MAX_BRIEFING_CHARACTERS, MAX_CONTEXT_CHARACTERS  # That module imports the domains.

        remaining = max(0, MAX_CONTEXT_CHARACTERS - len(config["mandatory_context"]["rendered"]) - 200)
        ctx, listing, projects = self.resolver.invocation_context(principal, project_id=config.get("project_id")), "", ""
        with self.app.database.read() as uow:
            ctx = self.app.current_context(ctx, uow)
            try:
                context, listing, projects = self._startup(
                    ctx, uow, min(remaining, MAX_BRIEFING_CHARACTERS if room is None else room))
            except DomainError as error:
                context = {"notices": [f"Working context unavailable: {error.code}"]}
        rendered = _rendered(context, listing, projects)
        if len(rendered) > remaining:
            rendered = ""
        result = {"rendered": rendered, "character_count": len(rendered), "bundle_hash": canonical_hash(context), "read_only": True,
                  "context_hash": context.get("context_hash"), "compact": True, "omitted_for_budget": not rendered}
        if include_material:
            result["material"] = context if rendered else None
        return result

    def opened(self, agent_id, session_id, text):
        """The native session ``session_id`` took up ``text`` as its first message. When that text holds the Projects section
        as it stands now, its conversation knows those goals and decisions, and the first Task read of each Project need not
        repeat them. Any other text records nothing, and neither does a failure: the read then sends them again."""
        if PROJECTS_HEADING not in text:
            return
        try:
            ctx = self.resolver.invocation_context(Principal(agent_id, 'agent'))
            with self.app.database.read() as uow:
                ctx = self.app.current_context(ctx, uow)
                session = uow.connection.execute('SELECT conversation_id FROM native_sessions WHERE id=? AND agent_id=?',
                                                 (session_id, agent_id)).fetchone()
                section, told = coordinator_projects_section(uow, ctx.allowed_project_ids)
            _, found, rest = text.partition(section)
            if session and found and (not rest or rest.startswith(('\n\n', '\n</'))):
                self.resolver.timeline_delivery.started(agent_id, session['conversation_id'], told)
        except Exception:  # noqa: BLE001 - the conversation is open; only a later read is longer
            logger.exception('What the start text of %s told could not be recorded', agent_id)
