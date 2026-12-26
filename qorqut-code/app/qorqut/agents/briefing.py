"""Every read goes through the ordinary authorized operations; relationships choose evidence, never a permission."""

from dataclasses import replace
import json

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, InvocationOptions, utc_now

from qorqut.catalog.packages import content_hash
from qorqut.composition import public_ids as host_public_ids
from qorqut.signoffs.execution import shown_state
from qorqut.transport import mcp_presentation
from .context import MAX_CONTEXT_CHARACTERS
from .roles import ORDUBASHY_ROLE

# Errors that leave a source out with a notice; any other error fails the briefing.
UNAVAILABLE = {"forbidden", "policy_denied", "not_found", "operation_unavailable", "scope_required",
               "document_unavailable", "document_conflict", "context_unavailable", "context_index_unavailable", "busy"}
GUIDANCE = {
    "Tasks": "tasks_list tasks_get tasks_create tasks_update tasks_assign tasks_comment tasks_complete "
             "crm_activity_list crm_activity_record",
    "Shared Context": "context_home context_object context_expand context_find personal_get",
    "Materials": "context_items_list context_items_get materials_update context_upload content_list content_get "
                 "context_items_archive",
    "Tables": "tables_list tables_get tables_rows_list tables_create tables_update tables_rows_write "
              "tables_thread_get tables_comment tables_follow crm_entries_list crm_entries_add crm_entries_update "
              "crm_entries_remove",
    "Own notes": "notes_list notes_get notes_update",
    "Relationships": "relationship_roles_list relationships_list relationships_get relationships_create "
                     "relationships_update relationships_remove",
    "Context review": "context_reviews_list context_review context_review_reopen",
    "Decisions and outcomes": "signoffs_list signoffs_get",
    "Completed actions": "actions_record actions_list actions_get actions_config_get",
}
# Section -> the characters kept for it, in display order.
QUOTAS = {"Team": 6500, "Current Work": 28000, "Decisions And Outcomes": 6500, "Needs Context Review": 5000,
          "Associations": 6500, "Related Context": 16000}


def _select(value, fields):
    return {key: value[key] for key in fields.split() if key in value}


class WorkBriefing:
    def __init__(self, application):
        self.application = application

    def build(self, principal, config):
        app = self.application
        ctx = app.policy.agent_resolver.invocation_context(principal, project_id=config.get("project_id"))
        with app.database.read() as uow:
            return _Briefing(app, app.current_context(ctx, uow), uow, config).build()


class _Briefing:
    def __init__(self, app, ctx, uow, config):
        self.app, self.ctx, self.uow, self.config = app, ctx, uow, config
        self.say = app.policy.agent_resolver.require_agentic_view().runtime_instructions().render
        self.tools = {tool["canonical_operation"]: tool["effective_mode"] for tool in config["tools"]
                      if tool["available"]}
        self.sections, self.notices = [], []
        self.seen_items, self.seen_edges = set(), set()
        self.work = []  # Active Tasks shown, in reading order.

    def notice(self, message):
        if message not in self.notices:
            self.notices.append(message)

    def read(self, name, args=None):
        if self.tools.get(name) != "allow":
            self.notice(f"{name}: not available under current grants; no data loaded.")
            return {}
        try:
            descriptor = self.app.registry.get(name)
            if descriptor.effect_kind != "read":
                raise DomainError("invalid_briefing", "Briefing sources must be read operations")
            arguments = self.app.registry.bind_arguments(name, args or {})
            namespace = self.app.namespace(self.ctx, descriptor, arguments)
            ctx = replace(self.ctx, project_id=None) if namespace == "global" else self.ctx
            self.app.authorize(ctx, descriptor, (), self.uow, namespace=namespace)
            return descriptor.read(ctx, arguments, InvocationOptions(), self.uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            self.notice(self.say("briefing-source-unavailable", VALUE0=name, VALUE1=str(error.code)))
            return {}

    def listing(self, name, key="items", args=None, limit=30):
        args = {**(args or {}), "limit": limit}
        result = self.read(name, args)
        if result.get("next_cursor") or result.get("has_more"):
            self.notice(self.say("briefing-pagination", VALUE0=name, VALUE1=json.dumps(args)))
        return result.get(key, [])

    def add(self, section, title, value, *, reason, read, limit=6500):
        """Composed only in ``render``, where the internal ids of all sections are named in one pass."""
        self.sections.append((section, title, value, reason, read, limit))

    def composed(self, title, value, reason, read, limit, names):
        body = json.dumps(mcp_presentation.named(value, names), ensure_ascii=False, indent=2)
        if len(body) > limit:
            body = body[:limit] + self.say("briefing-excerpt")
        title, read = (mcp_presentation.named_text(text, names) for text in (title, read))
        return f"### {title}\nIncluded because: {reason}.\nRead: {read}\n```text\n{body}\n```"

    def task(self, identity, reason):
        if ("task", identity) in self.seen_items:
            return
        self.seen_items.add(("task", identity))
        row = self.read("tasks_get", {"task_id": identity}).get("task")
        if not row or row.get("archived") or row.get("closed"):
            return
        self.add("Current Work", "Task: " + row["title"], _select(
            row, "id title revision updated_at status state closed archived description instructions details parent due "
                 "follow_up assignee_ids blocked_by unresolved_blockers tags fields notes"),
            reason=reason, read=f"tasks_get(task_id={identity})")
        self.work.append(identity)

    def tasks(self, limit, reason, **args):
        for row in self.listing("tasks_list", "tasks", {**args, "include_closed": False}, limit=limit):
            self.task(row["id"], reason)

    def related(self, item, reason):
        others = []
        for edge in self.listing("relationships_list", args={"item": item, "direction": "both"}, limit=50):
            if edge["source_item"].get("raw_source") or edge["target_item"].get("raw_source"):
                continue
            if edge["id"] not in self.seen_edges:
                self.seen_edges.add(edge["id"])
                self.add("Associations", "Directional relationship",
                         _select(edge, "id revision source target role context created_at updated_at"),
                         reason="connects you or your active work",
                         read=f"relationships_get(relationship_id={edge['id']})", limit=1500)
            others.append(edge["target_item"] if edge["source"] == item else edge["source_item"])
        for other in others:
            self.evidence(other, reason)

    def evidence(self, item, reason):
        kind, identity = item["type"], item["id"]
        if (kind, identity) in self.seen_items or item.get("raw_source") or item.get("archived"):
            return
        if kind == "task":
            return self.task(identity, reason)
        self.seen_items.add((kind, identity))
        value = _select(item, "type id label revision updated_at summary subtype material_type tags about role org "
                              "contact resource_type")
        note = item.get("kind") in ("project_note", "agent_note", "journal", "project_owned_note")
        # Only a short authored document is opened: never an upload, a conversation, table rows or posted content.
        if item.get("resource_type") == "documents" and (kind in ("topic", "person") or not item.get("summary") and (
                note or item.get("material_type") in ("document", "excerpt", "note"))):
            result = self.read("notes_get", {"document_id": identity}) if note else self.read(
                "context_get", {"document_id": identity, "max_chars": 5000})
            if document := result.get("document"):
                value["document"] = {
                    **_select(document, "id revision updated_at body metadata_stale truncated next_cursor continuation"),
                    "complete": result.get("complete", True),
                    **({"next_cursor": result["next_cursor"]} if result.get("next_cursor") else {})}
        self.add("Related Context", item.get("label", kind), value, reason=reason, limit=5500,
                 read=f"context_items_get(item={dict(type=kind, id=identity)}); then the owning domain's get tool")

    def project(self):
        people = self.read("assignees_list").get("assignees", [])
        self.add("Team", "Human collaborators", [person for person in people if person["kind"] == "human"],
                 reason="tasks can also be assigned to the owner or human teammates", read="assignees_list", limit=2000)
        self.tasks(40, "explicitly assigned to you (possibly with other assignees)", assignee_id=self.ctx.agent_id)
        self.related({"type": "agent", "id": self.ctx.agent_id},
                     "direct association with you; the edge role defines its meaning, not automatic ownership")
        if self.config["role"]["id"] == ORDUBASHY_ROLE:
            self.tasks(30, "project overview for your manager role; check assignee_ids")
        # Two expansions around the active work, never further.
        expanded = set()
        for _ in range(2):
            frontier = [identity for identity in self.work if identity not in expanded]
            for identity in frontier[:30]:
                expanded.add(identity)
                item = {"type": "task", "id": identity}
                self.related(item, f"related to active task {identity}; see its directional edge")
                reviews = [_select(row, "relationship_id role context direction pending source updated_at")
                           for row in self.listing("context_reviews_list", args={"item": item}, limit=20)
                           if row.get("available") and not row.get("source_item", {}).get("raw_source")]
                if reviews:
                    self.add("Needs Context Review", f"task {identity}", reviews, limit=3500,
                             reason="shared context is pending, not acknowledged by this briefing",
                             read=f"context_reviews_list(item={item})")
            if len(frontier) > 30:
                self.notice(self.say("briefing-neighborhood-limit"))

    def build(self):
        scope = {}
        if self.ctx.project_id:
            self.project()
        else:
            scope = {"scope": "global"}
            for agent in self.read("agents_list").get("agents", []):
                self.add("Team", agent.get("display_name", "Agent"),
                         _select(agent, "agent_id name display_name role assignment_brief status"),
                         reason="active teammate in selected scope", read=f"agents_get(agent_id={agent['agent_id']})",
                         limit=1800)
            self.notice(self.say("briefing-project-selection"))
        for listed in self.listing("signoffs_list", args={**scope, "proposer_principal_id": self.ctx.agent_id},
                                   limit=25):
            # Only the detail tells failures and outcomes; without it the proposal is left out.
            row = self.read("signoffs_get", {**scope, "signoff_id": listed["id"]}).get("signoff")
            if row:
                self.add("Decisions And Outcomes", row.get("title", "Signoff"), _select(
                    {**row, "state": shown_state(row)}, "id title state status_revision updated_at feedback decision "
                    "error affected_scope category decision_state execution_state platform outcome"),
                    reason="your proposal or owner feedback", read=f"signoffs_get(signoff_id={row['id']})", limit=2500)
        return self.render()

    def header(self, as_of):
        lines = ["## How To Operate", *(self.say("briefing-" + name) for name in (
            "refresh", "read-before-write", "relationships", "assignment-edges", "evidence-review", "grants"))]
        for label, names in GUIDANCE.items():
            available = [f"{name} [{self.tools[name]}]" for name in names.split() if name in self.tools]
            if available:
                lines.append(f"{label}: {', '.join(available)}")
        skills = [_select(skill, "name description generated_path owner") for skill in self.config.get("skills", [])]
        if skills:
            lines.append(self.say("briefing-skill-discovery", SKILLS=json.dumps(skills, ensure_ascii=False)))
        lines.append(self.say("briefing-tools"))
        return (f"# Live Work Briefing\nAs of {as_of} ({local_time.current_timezone()}: "
                f"{local_time.local(as_of):%Y-%m-%d %H:%M}" + self.say("briefing-evidence") + "\n".join(lines))

    def render(self):
        pairs = [pair for _, title, value, _, read, _ in self.sections for pair in (
            *mcp_presentation.internal_ids(value), *mcp_presentation.internal_text_ids(title),
            *mcp_presentation.internal_text_ids(read))]
        names = host_public_ids.names(self.uow, pairs)
        bodies = {section: [] for section in QUOTAS}
        for section, *entry in self.sections:
            bodies[section].append(self.composed(*entry, names))
        as_of = utc_now()
        parts = [self.header(as_of)]
        budget = max(0, MAX_CONTEXT_CHARACTERS - len(self.config["mandatory_context"]["rendered"]) - 2)
        remaining = max(0, budget - len(parts[0]) - 5000)  # 5000 characters stay for the omissions.
        headings = {section: f"\n\n## {section}\n\n" for section in QUOTAS}
        selected, deferred, counts, omitted = {}, {}, {}, {}
        for section, quota in QUOTAS.items():
            room = min(quota, max(0, remaining - len(headings[section])))
            selected[section], deferred[section] = [], []
            for body in bodies[section]:
                fits = len(body) + 2 <= room
                (selected if fits else deferred)[section].append(body)
                room -= len(body) + 2 if fits else 0
            if selected[section]:
                remaining -= len(headings[section]) + sum(len(body) + 2 for body in selected[section])
        # Room that a section did not use is shared by the ones that need more.
        for section, chosen in selected.items():
            for body in deferred[section]:
                cost = len(body) + 2 + (0 if chosen else len(headings[section]))
                if cost <= remaining:
                    chosen.append(body)
                    remaining -= cost
                else:
                    omitted[section] = omitted.get(section, 0) + 1
            if chosen:
                parts.append(headings[section] + "\n\n".join(chosen))
                counts[section] = len(chosen)
        notices = "\n\n## Coverage And Omissions\n"
        if omitted:
            notices += (f"\nBudget-excluded records by section: {json.dumps(omitted)}. Retrieve through the tools above.")
        notices += "\n" + ("\n".join(self.notices)
                           or "Selected queries completed; this is not an exhaustive project inventory.")
        if len(notices) > 4900:
            notices = notices[:4800] + self.say("briefing-truncated")
        rendered = "".join(parts) + notices
        if len(rendered) > budget:
            rendered = self.say("briefing-omitted")
        if len(rendered) > budget:
            rendered = ""
        return {"rendered": rendered, "character_count": len(rendered), "bundle_hash": content_hash(rendered.encode()),
                "as_of": as_of, "included_counts": counts, "omitted_counts": omitted, "read_only": True}
