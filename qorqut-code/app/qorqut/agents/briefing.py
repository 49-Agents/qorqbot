"""Live, read-only work orientation assembled from authorized domain reads.

Configuration is cached; this projection is deliberately not. Relationships
select evidence, never permissions or implicit responsibility.
"""

from dataclasses import replace
import json

from qorqut_operations import local_time

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.composition import public_ids as host_public_ids
from qorqut.signoffs.execution import shown_state
from qorqut.transport import mcp_presentation
from qorqut_operations.contracts import DomainError, InvocationOptions, utc_now
from qorqut.catalog.packages import content_hash
from .context import MAX_CONTEXT_CHARACTERS


UNAVAILABLE = {"forbidden", "policy_denied", "not_found", "operation_unavailable",
               "scope_required", "document_unavailable", "document_conflict",
               "context_unavailable", "context_index_unavailable", "busy"}

GUIDANCE = (
    ("Tasks", ("tasks_list", "tasks_get", "tasks_create", "tasks_update", "tasks_assign", "tasks_comment", "tasks_complete",
               "crm_activity_list", "crm_activity_record")),
    ("Shared Context", ("context_home", "context_object", "context_expand", "context_find", "personal_get")),
    ("Materials", ("context_items_list", "context_items_get", "materials_update", "context_upload", "content_list", "content_get", "context_items_archive")),
    ("Tables", ("tables_list", "tables_get", "tables_rows_list", "tables_create", "tables_update", "tables_rows_write",
                "tables_thread_get", "tables_comment", "tables_follow",
                "crm_entries_list", "crm_entries_add", "crm_entries_update", "crm_entries_remove")),
    ("Own notes", ("notes_list", "notes_get", "notes_update")),
    ("Relationships", ("relationship_roles_list", "relationships_list", "relationships_get", "relationships_create", "relationships_update", "relationships_remove")),
    ("Context review", ("context_reviews_list", "context_review", "context_review_reopen")),
    ("Decisions and outcomes", ("signoffs_list", "signoffs_get")),
    ("Completed actions", ("actions_record", "actions_list", "actions_get", "actions_config_get")),
)


def select(value, fields):
    return {key: value[key] for key in fields if key in value}


class WorkBriefing:
    def __init__(self, application):
        self.application = application

    def build(self, principal, config):
        resolver = self.application.policy.agent_resolver
        ctx = resolver.invocation_context(principal, project_id=config.get("project_id"))
        with self.application.database.read() as uow:
            ctx = self.application.current_context(ctx, uow)
            return _Briefing(self.application, ctx, uow, config).build()


class _Briefing:
    def __init__(self, app, ctx, uow, config):
        self.app, self.ctx, self.uow, self.config = app, ctx, uow, config
        self.instructions = app.policy.agent_resolver.require_agentic_view().runtime_instructions()
        self.tools = {tool["canonical_operation"]: tool for tool in config["tools"] if tool["available"]}
        self.sections = []
        self.notices = []
        self.seen_items, self.seen_edges = set(), set()
        self.work = {}

    def read(self, name, args=None):
        if name not in self.tools or self.tools[name]["effective_mode"] != "allow":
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
            self.notice(self.instructions.render('briefing-source-unavailable', VALUE0=f'{name}', VALUE1=f'{error.code}'))
            return {}

    def notice(self, message):
        if message not in self.notices:
            self.notices.append(message)

    def listing(self, name, key="items", args=None, limit=30):
        args = {**(args or {}), "limit": limit}
        result = self.read(name, args)
        if result.get("next_cursor") or result.get("has_more"):
            self.notice(self.instructions.render('briefing-pagination', VALUE0=f'{name}', VALUE1=f'{json.dumps(args, ensure_ascii=True)}'))
        return result.get(key, [])

    def add(self, section, title, value, *, reason, read=None, limit=6500):
        """One section, kept as it was read: it is composed once the whole briefing is known, so every internal id it
        prints (in the record it shows and in the read hint beside it) is named in one pass."""
        self.sections.append((section, title, value, reason, read, limit))

    def composed(self, section, title, value, reason, read, limit, names):
        body = json.dumps(mcp_presentation.named(value, names), ensure_ascii=False, indent=2)
        if len(body) > limit:
            body = body[:limit] + self.instructions.render('briefing-excerpt')
        return (section, f"### {mcp_presentation.named_text(title, names)}\nIncluded because: {reason}.\n"
            + (f"Read: {mcp_presentation.named_text(read, names)}\n" if read else "") + "```text\n" + body + "\n```")

    def active(self, kind, row):
        return not (row.get("archived") or row.get("closed"))

    def load_work(self, kind, identity, reason):
        key = (kind, identity)
        if key in self.seen_items:
            return
        self.seen_items.add(key)
        operation = "tasks_get"
        row = self.read(operation, {kind + "_id": identity}).get(kind)
        if not row or not self.active(kind, row):
            return
        fields = ("id", "title", "revision", "updated_at", "status", "state", "closed", "archived",
                  "description", "instructions", "details", "parent",
                  "due", "follow_up", "assignee_ids", "blocked_by", "unresolved_blockers", "tags", "fields", "notes")
        self.add("Current Work", kind.title() + ": " + row["title"], select(row, fields),
                 reason=reason, read=f"{operation}({kind}_id={identity})")
        self.work[key] = row

    def relationships(self, item):
        found = self.listing("relationships_list", args={"item": item, "direction": "both"}, limit=50)
        related = []
        for edge in found:
            if edge["source_item"].get("raw_source") or edge["target_item"].get("raw_source"):
                continue
            if edge["id"] not in self.seen_edges:
                self.seen_edges.add(edge["id"])
                self.add("Associations", "Directional relationship", select(edge,
                    ("id", "revision", "source", "target", "role", "context", "created_at", "updated_at")),
                    reason="connects you or your active work", read=f"relationships_get(relationship_id={edge['id']})", limit=1500)
            other = edge["target_item"] if edge["source"] == item else edge["source_item"]
            related.append(other)
        return related

    def evidence(self, item, reason):
        key = (item["type"], item["id"])
        if key in self.seen_items or item.get("raw_source") or item.get("archived"):
            return
        if item["type"] == "task":
            self.load_work(*key, reason)
            return
        self.seen_items.add(key)
        # Never hydrate raw uploads, complete conversations, table rows or posted content.
        value = select(item, ("type", "id", "label", "revision", "updated_at", "summary", "subtype", "material_type", "tags", "about", "role", "org", "contact", "resource_type"))
        document = item.get("resource_type") == "documents"
        note = item.get("kind") in {"project_note", "agent_note", "journal", "project_owned_note"}
        expand = item["type"] in {"topic", "person"} or (not item.get("summary") and
            (note or item.get("material_type") in {"document", "excerpt", "note"}))
        if document and expand:
            operation = "notes_get" if note else "context_get"
            result = self.read(operation, {"document_id": item["id"], **({} if note else {"max_chars": 5000})})
            doc = result.get("document")
            if doc:
                value["document"] = select(doc, ("id", "revision", "updated_at", "body", "metadata_stale", "truncated", "next_cursor", "continuation"))
                value["document"]["complete"] = result.get("complete", True)
                if result.get("next_cursor"):
                    value["document"]["next_cursor"] = result["next_cursor"]
        self.add("Related Context", item.get("label", item["type"]), value, reason=reason,
                 read=f"context_items_get(item={dict(type=item['type'], id=item['id'])}); then the owning domain's get tool", limit=5500)

    def build(self):
        team = [] if self.ctx.project_id else self.read("agents_list").get("agents", [])
        for agent in team:
            self.add("Team", agent.get("display_name", "Agent"), select(agent,
                ("agent_id", "name", "display_name", "role", "assignment_brief", "status")),
                reason="active teammate in selected scope", read=f"agents_get(agent_id={agent['agent_id']})", limit=1800)
        if self.ctx.project_id:
            people = self.read("assignees_list").get("assignees", [])
            self.add("Team", "Human collaborators", [p for p in people if p["kind"] == "human"],
                     reason="tasks can also be assigned to the owner or human teammates", read="assignees_list", limit=2000)
        if self.ctx.project_id:
            # Own work comes first, even for managers; broader work is explicitly labelled.
            for task in self.listing("tasks_list", "tasks", {"assignee_id": self.ctx.agent_id, "include_closed": False}, limit=40):
                self.load_work("task", task["id"], "explicitly assigned to you (possibly with other assignees)")
            direct = self.relationships({"type": "agent", "id": self.ctx.agent_id})
            for item in direct:
                self.evidence(item, "direct association with you; the edge role defines its meaning, not automatic ownership")
            if self.config["role"]["id"] == ORDUBASHY_ROLE:
                for row in self.listing("tasks_list", "tasks", {"include_closed": False}, limit=30):
                    self.load_work("task", row["id"], "project overview for your manager role; check assignee_ids")
            # Task -> related work -> nearby context, bounded to two expansions, never recursive.
            expanded = set()
            for _ in range(2):
                frontier = [key for key in self.work if key not in expanded]
                for key in frontier[:30]:
                    expanded.add(key)
                    item = {"type": key[0], "id": key[1]}
                    for other in self.relationships(item):
                        self.evidence(other, f"related to active {key[0]} {key[1]}; see its directional edge")
                    reviews = self.listing("context_reviews_list", args={"item": item}, limit=20)
                    available = [select(r, ("relationship_id", "role", "context", "direction", "pending", "source", "updated_at"))
                                 for r in reviews if r.get("available") and not r.get("source_item", {}).get("raw_source")]
                    if available:
                        self.add("Needs Context Review", f"{key[0]} {key[1]}", available,
                                 reason="shared context is pending, not acknowledged by this briefing", read=f"context_reviews_list(item={item})", limit=3500)
                if len(frontier) > 30:
                    self.notice(self.instructions.render('briefing-neighborhood-limit'))
        else:
            self.notice(self.instructions.render('briefing-project-selection'))
        # The Signoff reads take Global by name; a selected project is already the caller's context.
        scope = {} if self.ctx.project_id else {"scope": "global"}
        signoffs = self.listing("signoffs_list", args={**scope, "proposer_principal_id": self.ctx.agent_id}, limit=25)
        for row in signoffs:
            # Detail includes failures and applied outcomes that list DTOs omit. A refused or missing detail leaves the
            # whole proposal out: its list row would still name it. The read has already noted what was not available.
            row = self.read("signoffs_get", {**scope, "signoff_id": row["id"]}).get("signoff")
            if not row:
                continue
            row = {**row, "state": shown_state(row)}
            self.add("Decisions And Outcomes", row.get("title", "Signoff"), select(row,
                ("id", "title", "state", "status_revision", "updated_at", "feedback", "decision", "error", "affected_scope", "category", "decision_state", "execution_state", "platform", "outcome")),
                reason="your proposal or owner feedback", read=f"signoffs_get(signoff_id={row['id']})", limit=2500)
        return self.render()

    def render(self):
        guidance = ["## How To Operate", self.instructions.render('briefing-refresh'),
            self.instructions.render('briefing-read-before-write'),
            self.instructions.render('briefing-relationships'),
            self.instructions.render('briefing-assignment-edges'),
            self.instructions.render('briefing-evidence-review'),
            self.instructions.render('briefing-grants')]
        instructions = self.instructions
        # Every internal id the sections show is named here, in one pass, before any section is cut to its size.
        pairs = [pair for section in self.sections for pair in
                 (*mcp_presentation.internal_ids(section[2]), *mcp_presentation.internal_text_ids(section[1]),
                  *mcp_presentation.internal_text_ids(section[4] or ""))]
        public = host_public_ids.names(self.uow, pairs)
        self.sections = [self.composed(*section, public) for section in self.sections]
        for label, names in GUIDANCE:
            available = [f"{name} [{self.tools[name]['effective_mode']}]" for name in names if name in self.tools]
            if available:
                guidance.append(label + ": " + ", ".join(available))
        skills = [select(skill, ("name", "description", "generated_path", "owner")) for skill in self.config.get("skills", [])]
        if skills:
            guidance.append(self.instructions.render('briefing-skill-discovery', SKILLS=json.dumps(skills, ensure_ascii=False)))
        guidance.append(instructions.render("briefing-tools"))
        as_of = utc_now()
        here = local_time.local(as_of)
        header = ("# Live Work Briefing\nAs of " + as_of + " (" + local_time.current_timezone() + ": "
            + here.strftime("%Y-%m-%d %H:%M") + instructions.render("briefing-evidence")
            + "\n".join(guidance))
        budget = max(0, MAX_CONTEXT_CHARACTERS - len(self.config["mandatory_context"]["rendered"]) - 2)
        # Reserve room for truthful omissions; never truncate the mandatory configuration.
        remaining = max(0, budget - len(header) - 5000)
        parts, counts, omitted = [header], {}, {}
        quotas = {"Team": 6500, "Current Work": 28000, "Decisions And Outcomes": 6500,
                  "Needs Context Review": 5000, "Associations": 6500, "Related Context": 16000}
        selected, deferred = {}, {}
        for section in quotas:
            entries = [body for group, body in self.sections if group == section]
            heading_size = len("\n\n## " + section + "\n\n")
            room = min(quotas[section], max(0, remaining - heading_size))
            selected[section], deferred[section] = [], []
            for body in entries:
                if len(body) + 2 > room:
                    deferred[section].append(body)
                    continue
                selected[section].append(body)
                room -= len(body) + 2
            if selected[section]:
                remaining -= heading_size + sum(len(body) + 2 for body in selected[section])
        # Quotas protect later sections from starvation; unused space is shared.
        for section in quotas:
            for body in deferred[section]:
                cost = len(body) + 2 + (len("\n\n## " + section + "\n\n") if not selected[section] else 0)
                if cost <= remaining:
                    selected[section].append(body)
                    remaining -= cost
                else:
                    omitted[section] = omitted.get(section, 0) + 1
            if selected[section]:
                parts.append("\n\n## " + section + "\n\n" + "\n\n".join(selected[section]))
                counts[section] = len(selected[section])
        notices = "\n\n## Coverage And Omissions\n"
        if omitted:
            notices += "\nBudget-excluded records by section: " + json.dumps(omitted) + ". Retrieve through the tools above."
        notices += "\n" + ("\n".join(self.notices) or "Selected queries completed; this is not an exhaustive project inventory.")
        if len(notices) > 4900:
            notices = notices[:4800] + instructions.render("briefing-truncated")
        rendered = "".join(parts) + notices
        if len(rendered) > budget:
            rendered = instructions.render("briefing-omitted")
            if len(rendered) > budget:
                rendered = ""
        return {"rendered": rendered, "character_count": len(rendered), "bundle_hash": content_hash(rendered.encode()),
                "as_of": as_of, "included_counts": counts, "omitted_counts": omitted, "read_only": True}
