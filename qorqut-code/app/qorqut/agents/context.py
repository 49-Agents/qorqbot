"""Deterministic, bounded mandatory instruction composition."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import urlsplit
from typing import Mapping

from markdown_it import MarkdownIt

from qorqut.catalog.packages import ArtifactPackage, content_hash
from qorqut_operations.contracts import DomainError, canonical_bytes
from .models import AgentProfile
from .roles import SUPPORTED_GLOBAL_ROLES
from qorqut_agentic.behavior import composition as instruction_policy
from qorqut.agentic.text import bundled, render

# A generous total delivery budget, roughly 60k tokens for ordinary English.
# This is a character bound, not an assertion about a model's tokenizer.
MAX_CONTEXT_CHARACTERS = 250000
# A start's opening message carries no more briefing than this; a longer one is replaced by a pointer to the reads.
MAX_BRIEFING_CHARACTERS = 80_000


FILES_LINK_GUIDANCE = (bundled("host", "app/qorqut/agentic/assets/files-link-guidance.md"))


@dataclass(frozen=True)
class ContextSource:
    document_id: str
    text: str
    revision: int | str
    content_hash: str
    source_path: str
    source_kind: str = "document"
    section_selector: str | None = None
    preserve_text: bool = False

    def selected_text(self) -> str:
        if self.section_selector:
            return markdown_section(self.text, self.section_selector)
        return self.text if self.preserve_text else self.text.strip()


def markdown_section(text: str, title: str = "Agent Brief") -> str:
    """Select one real Markdown heading, including nested headings and fences."""
    tokens = MarkdownIt("commonmark").parse(text)
    matches = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and tokens[index + 1].content.strip() == title:
            matches.append(index)
    if len(matches) != 1:
        raise DomainError("missing_context_section" if not matches else "ambiguous_context_section",
                          f"Expected exactly one Markdown heading '{title}'")
    index = matches[0]
    token = tokens[index]
    start = token.map[1]
    level = int(token.tag[1:])
    lines = text.splitlines()
    end = len(lines)
    for following in tokens[index + 3:]:
        if following.type == "heading_open" and int(following.tag[1:]) <= level:
            end = following.map[0]
            break
    result = "\n".join(lines[start:end]).strip()
    if not result:
        raise DomainError("missing_context_section", f"Mandatory Markdown section '{title}' is empty")
    return result


def project_aliases(row) -> list[str]:
    """Explicit settings aliases, then slug, domain, website and email domain; never the display name."""
    config = row.get("config_json") or {}
    if isinstance(config, str):
        config = json.loads(config)
    explicit = config.get("aliases") if isinstance(config.get("aliases"), (list, tuple)) else ()
    website = config.get("website") if isinstance(config.get("website"), str) else ""
    email = config.get("email") if isinstance(config.get("email"), str) else ""
    candidates = [*explicit, config.get("name"), row.get("slug"), config.get("domain"),
                  urlsplit(website).hostname if "://" in website else website, email.rpartition("@")[2]]
    key = lambda text: re.sub(r"[^a-z0-9]", "", text.lower())
    seen, result = {key(str(row.get("display_name") or row.get("name") or ""))}, []
    for item in candidates:
        text = " ".join(item.split())[:60] if isinstance(item, str) else ""
        if text and key(text) and key(text) not in seen:
            seen.add(key(text))
            result.append(text)
    return result


def project_directory(projects, *, agentic_view=None, described=None) -> str:
    """One entry per active project: name, ID, its parent when it is a subproject, and one-liner. With ``described``, only
    the projects of those IDs keep their one-liner."""
    lines = []
    def name(row):
        return row.get("display_name") or row.get("name") or row["id"]
    names = {row["id"]: name(row) for row in projects}
    for item in sorted(projects, key=lambda row: name(row).lower()):
        config = item.get("config_json") or {}
        if isinstance(config, str):
            config = json.loads(config)
        one_liner = " ".join(str(config.get("one_liner") or "").split())
        if len(one_liner) > 300:
            one_liner = one_liner[:299].rsplit(" ", 1)[0] + "…"
        if described is not None and item["id"] not in described:
            one_liner = ""
        aliases = project_aliases(item)
        parent = item.get("parent_id")
        line = (f"- {name(item)} ({item['id']})."
                + (f" Subproject of {names.get(parent, parent)}." if parent else "")
                + (f" Also called: {', '.join(aliases)}." if aliases else "") + (f" {one_liner}" if one_liner else ""))
        lines.append(line)
    if not lines:
        return "No active authorized projects."
    return ((bundled("host", "app/qorqut/agentic/assets/project-aliases.md") if agentic_view is None else
             render(agentic_view, "host", "app/qorqut/agentic/assets/project-aliases.md"))
            + "\n".join(lines))


def compose_context(profile: AgentProfile, role: ArtifactPackage, sources: Mapping[str, ContextSource], *,
                    effective_config_id: str, workspace: str, project: Mapping | None,
                    allowed_projects: tuple[Mapping, ...] = (), owner_name: str = "Owner",
                    available_operations: frozenset[str] = frozenset(), context_home: str | None = None, agentic_view=None, extension_guidance=(), code_workspace: str | None = None,
) -> dict:
    entries, rendered = [], []

    def add(title: str, source: ContextSource, reason: str) -> None:
        try:
            body = source.selected_text()
        except DomainError as exc:
            raise DomainError(exc.code, f"{source.document_id}: {exc.message}") from exc
        if not body.strip():
            raise DomainError("missing_context", f"Mandatory context is empty: {source.document_id}")
        header = f"## {title}\n[source={source.document_id}; revision={source.revision}; hash={source.content_hash}]"
        rendered.append((title, header + "\n" + body))
        entries.append({"document_id": source.document_id, "source_id": source.document_id,
                        "source_kind": source.source_kind, "source_path": source.source_path,
                        "section_selector": source.section_selector, "revision": source.revision,
                        "hash": source.content_hash, "required": True, "character_count": len(body),
                        "inclusion_reason": reason})

    def derived(title: str, body: str, key: str, reason: str) -> None:
        add(title, ContextSource(key, body, profile.revision, content_hash(body.encode()),
                                 "profile:" + profile.agent_id, "profile"), reason)

    def required(key: str) -> ContextSource:
        if key not in sources:
            raise DomainError("missing_context", f"Missing registered mandatory context: {key}")
        return sources[key]

    # Only a supported global is rendered.
    if role.id not in SUPPORTED_GLOBAL_ROLES:
        raise DomainError("invalid_profile", "Mandatory context renders only a supported global agent")
    identity = (render(agentic_view, "host", "app/qorqut/agentic/assets/identity.md", DISPLAY_NAME=str(profile.data['display_name']), NAME=str(profile.data['name']), AGENT_ID=str(profile.agent_id), ROLE_ID=str(role.id), ROLE_VERSION=str(role.version), OWNER_NAME=str(owner_name), ASSIGNMENT=str(profile.data['assignment_brief']), PROFILE_REVISION=str(profile.revision), CONFIGURATION=str(effective_config_id)))
    identity += render(agentic_view, "host", "app/qorqut/agentic/assets/scope.md", PROJECT_COUNT=str(len(allowed_projects)))
    identity += "\nGlobal capabilities: " + (", ".join(profile.scope.global_capabilities) or "none") + "."
    derived("Identity And Assignment", identity, "profile:" + profile.agent_id, "Mandatory current identity and assignment")
    if role.id == 'ordubashy':
        from qorqut.transport import mcp_short  # the transport imports the agents
        derived("Core Working Rules", agentic_view.runtime_instructions().render('ordubashy-core'),
                "agentic:ordubashy-core", "Canonical operational intake and delegation workflow")
        derived("Shared Field Rules", mcp_short.guide(agentic_view.tool_instructions()), "transport:shared-field-rules",
                "What this agent's tool forms leave out")
    add("Universal Foundation", required("foundation"), "Common rules for every registered agent")
    working_rules = render(agentic_view, "host", "app/qorqut/agentic/assets/working-rules.md")
    add("Working Rules", ContextSource("core:working-rules", working_rules, 1, content_hash(working_rules.encode()),
        "qorqut-core:working-rules", "core"), "Paying, doing the work's own steps and looking first, for every agent")
    response_style = render(agentic_view, "host", "app/qorqut/agentic/assets/response-style.md")
    add("Response Style", ContextSource("core:response-style", response_style, 1,
        content_hash(response_style.encode()), "qorqut-core:response-style", "core"),
        "Default concise, clear replies for every agent")
    add("User Preferences", required("user-preferences/preferences"), "Canonical preferences for every agent")
    add("Scope Operating Brief", required(role.manifest["scope_brief"]), "Selected scope has no implicit exceptions")
    brief = agentic_view.role_brief(role)
    add("Role Brief", ContextSource(f"role:{role.id}@{role.version}", brief["body"],
        brief["revision"], brief["sha256"], brief["path"], "agentic"), "Current authored mandatory responsibilities")
    toolkit = render(agentic_view, "host", "app/qorqut/agentic/assets/toolkit.md",
                     TOOLKIT_COMMAND=shlex.quote(str(Path(workspace) / ".qorqut/agentic")))
    add("Agentic Toolkit", ContextSource("core:agentic-toolkit", toolkit, 1, content_hash(toolkit.encode()),
        "qorqut-core:agentic-toolkit", "core"), "Current native authoring, catalog and progress guidance")
    add("Ecosystem Orientation", required("ecosystem"), "Approved ecosystem facts")
    derived("Projects", project_directory(allowed_projects, agentic_view=agentic_view),
            "projects:" + profile.agent_id, "Active authorized projects with a short orientation")
    if project is not None:
        # The shared published graph (Context Home below) is the current Context orientation. The authored
        # ICP and Brand documents stay ordinary scoped sources read through their document APIs; they are neither an
        # always-injected brief nor a fallback for an unreadable graph.
        aliases = project_aliases(project)
        derived("Selected Project", render(agentic_view, "host", "app/qorqut/agentic/assets/selected-project.md", PROJECT_NAME=str(project['display_name']), PROJECT_ID=str(project['id']), PROJECT_REVISION=str(project['revision']))
                + (f" Also called: {', '.join(aliases)}." if aliases else "") + render(agentic_view, "host", "app/qorqut/agentic/assets/selected-scope.md"),
                "project:" + project["id"], "Explicit permitted project orientation")
    if context_home:
        derived("Context Home", context_home, "context:published",
                render(agentic_view, "host", "app/qorqut/agentic/assets/context-provenance.md"))
    if project is not None:
        config = project.get("config_json", {})
        if isinstance(config, str):
            config = json.loads(config)
        authority = config.get("engineering", {})
        derived("Engineering workspace and authority",
            (render(agentic_view, "host", "app/qorqut/agentic/assets/code-root.md", WORKSPACE=code_workspace) if code_workspace else "")
            + "Authority (owner/Ordubashy-managed; absent targets are unconfigured): " + canonical_bytes(authority).decode()
            + "\nRegistered repositories: " + canonical_bytes(config.get("code", [])).decode(),
            "engineering:" + project["id"], "Current repository and deployment ownership; no credential values")
    plugins = ", ".join(f"{item['id']}@{item['version']}" for item in profile.data["plugins"]) or "none"
    parameters = "\n".join(f"{item['id']} parameters: {canonical_bytes(item['config']).decode()}" for item in profile.data["plugins"])
    # Explicit resource reads retain the host inventory contracts; Agentic selects and orders them.
    guidance_by_name = {
        "software-ownership": render(agentic_view, "host", "app/qorqut/agentic/assets/software-ownership.md"),
        "startup": render(agentic_view, "host", "app/qorqut/agentic/assets/startup.md"),
        "completion-report": render(agentic_view, "host", "app/qorqut/agentic/assets/completion-report.md"),
        "thread-replies": render(agentic_view, "host", "app/qorqut/agentic/assets/thread-replies.md"),
        "owner-decisions": render(agentic_view, "host", "app/qorqut/agentic/assets/owner-decisions.md"),
        "trusted-handoffs": render(agentic_view, "host", "app/qorqut/agentic/assets/trusted-handoffs.md"),
        "project-briefing": render(agentic_view, "host", "app/qorqut/agentic/assets/project-briefing.md"),
        "capability-handoffs": render(agentic_view, "host", "app/qorqut/agentic/assets/capability-handoffs.md"),
        "environment-set": render(agentic_view, "host", "app/qorqut/agentic/assets/environment-set.md"),
        "environment-get": render(agentic_view, "host", "app/qorqut/agentic/assets/environment-get.md"),
        "operation-batches": render(agentic_view, "host", "app/qorqut/agentic/assets/operation-batches.md"),
        "task-overview": render(agentic_view, "host", "app/qorqut/agentic/assets/task-overview.md"),
        "environment-list": render(agentic_view, "host", "app/qorqut/agentic/assets/environment-list.md"),
        "files-link-guidance": render(agentic_view, "host", "app/qorqut/agentic/assets/files-link-guidance.md"),
        "team-queue": render(agentic_view, "host", "app/qorqut/agentic/assets/team-queue.md"),
        "backlog": render(agentic_view, "host", "app/qorqut/agentic/assets/backlog.md"),
        "private-owner-replies": render(agentic_view, "host", "app/qorqut/agentic/assets/private-owner-replies.md"),
        "task-assignment": render(agentic_view, "host", "app/qorqut/agentic/assets/task-assignment.md"),
        "task-relations": render(agentic_view, "host", "app/qorqut/agentic/assets/task-relations.md"),
        "signoff-evidence": render(agentic_view, "host", "app/qorqut/agentic/assets/signoff-evidence.md"),
        "learning-review": render(agentic_view, "host", "app/qorqut/agentic/assets/learning-review.md"),
        "context-reads": render(agentic_view, "host", "app/qorqut/agentic/assets/context-reads.md"),
    }
    orientation = [render(agentic_view, "host", "app/qorqut/agentic/assets/workspace.md", WORKSPACE=str(workspace))]
    orientation.extend(guidance_by_name[path]
                       for path in instruction_policy.LEADING_ORIENTATION)
    from .preferences import plugin_discovery_guidance
    orientation.append(plugin_discovery_guidance(agentic_view.runtime_instructions()))
    orientation.extend(extension_guidance)
    session = role.id == 'session'
    if session:
        guidance_by_name["session-report"] = render(agentic_view, "host", "app/qorqut/agentic/assets/session-report.md")
    orientation.extend(guidance_by_name[path]
                       for path in instruction_policy.orientation_tail(available_operations, session=session))
    # A session has no inbox loop; only the other roles carry the inbox guidance.
    if not session and {'inbox_list', 'inbox_acknowledge'} <= available_operations:
        inbox_instructions = render(agentic_view, "host", "app/qorqut/agentic/assets/inbox.md")
        add("Agent inbox", ContextSource("core:agent-inbox", inbox_instructions, 1,
            content_hash(inbox_instructions.encode()), "qorqut-core:agent-inbox", "core"),
            "Built-in agent startup and inbox handling")
    orientation.extend(guidance_by_name[path]
                       for path in instruction_policy.capability_guidance(available_operations))
    work = ("\n".join(orientation) + "\n" + render(agentic_view, "host", "app/qorqut/agentic/assets/plugins.md", PLUGINS=str(plugins))
            + (parameters + "\n" if parameters else "")
            + ((render(agentic_view, "host", "app/qorqut/agentic/assets/context-evidence.md")) if context_home else
               render(agentic_view, "host", "app/qorqut/agentic/assets/context-unavailable.md"))
            + render(agentic_view, "host", "app/qorqut/agentic/assets/current-configuration.md", CONFIGURATION=str(effective_config_id)))
    derived("Work Orientation", work, "work:" + profile.agent_id, "Queues, own documents, selected abilities, and expanded evidence roots")
    bundle = instruction_policy.assemble_sections(
        render(agentic_view, "host", "app/qorqut/agentic/assets/configuration-header.md", CONFIGURATION=str(effective_config_id)), rendered)
    if len(bundle) > MAX_CONTEXT_CHARACTERS:
        raise DomainError("context_budget_exceeded", f"Mandatory context contains {len(bundle)} characters; maximum is {MAX_CONTEXT_CHARACTERS}",
                          details={"character_count": len(bundle), "limit": MAX_CONTEXT_CHARACTERS,
                                   "sources": [{"id": entry["source_id"], "characters": entry["character_count"]} for entry in entries]})
    rules, facts = instruction_policy.split_sections(
        render(agentic_view, "host", "app/qorqut/agentic/assets/configuration-header.md", CONFIGURATION=str(effective_config_id)), rendered)
    return {"rendered": bundle, "instructions": rules, "context": facts, "entries": entries,
            "character_count": len(bundle), "bundle_hash": content_hash(bundle.encode())}
