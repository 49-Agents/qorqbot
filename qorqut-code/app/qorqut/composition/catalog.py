"""Authority metadata for the retained v1 catalog; handlers install separately.

Every operation name, alias, exposure, owner restriction and scope is the deployed v1 one. This is host data: the
engine ships no operation names. ``builtin_registry`` returns the one open ``OperationRegistry`` that trusted assembly
then registers every domain, transport and program handler on; the assembly freezes it before it serves traffic."""

from dataclasses import replace
from types import MappingProxyType

from qorqut_context.integration.registration import CONTEXT_ENTRIES
from qorqut_operations.actions import ACTION_ENTRIES
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.crm import CATALOG_ENTRIES as CRM_ENTRIES
from qorqut_operations.application.registry import CatalogEntry, OperationRegistry
from qorqut_operations.inbox.catalog import BROADCAST_READ_ENTRIES, MUTATION_ENTRIES, READ_ENTRIES
from qorqut_operations.relationships.operations import RELATIONSHIP_ENTRIES
from qorqut_operations.routines.operations import ROUTINE_ENTRIES
from qorqut_operations.signoffs.service import SIGNOFF_ENTRIES
from qorqut_operations.tags import TAG_ENTRIES
from qorqut_operations.tasks import TASK_ENTRIES

from qorqut.extensions import NO_EXTENSIONS

# The Operations engine owns the authority metadata (and handlers) of its Signoff, routine and neutral Context
# relationship/review operations (deployed v1 catalog lines, unchanged) and of the operational records: the shared tag
# catalog, Tasks and Actions. Context owns that of its queue, reads, filing, source, edit and question operations
# (``qorqut_context.integration.registration``). They are declared here once so every host registration can name them;
# their handlers are installed with ``install_contribution`` when each service is constructed.
# ``BUILTIN_CATALOG`` below holds only the host's own operations.
ENGINE_ENTRIES = (*SIGNOFF_ENTRIES, *ROUTINE_ENTRIES, *RELATIONSHIP_ENTRIES, *TAG_ENTRIES, *TASK_ENTRIES, *ACTION_ENTRIES,
                  *CRM_ENTRIES, *CONTEXT_ENTRIES)

# Working memory and the agent plan files (``working_memory_get``/``working_memory_update``, ``plans_list``/``plans_get``/
# ``plans_set``) are removed as features and have no handler installed, so they are never offered or callable. Their names stay
# declared here because published roles and saved profiles still name some of them, and a permission map that names an operation
# the registry does not know is refused as a whole.
_READS = """
project_progress_get
project_briefing
files_link
dashboard_summary_get
global_progress_get
working_memory_get agent_context_get agent_runtime_get operations_describe
agents_activity_list
tables_list tables_get tables_rows_list tables_history
data_uploads_list data_uploads_get
agent_config_get agents_list agents_get permissions_get
plans_list plans_get notes_list notes_get
assets_list assets_get content_list content_get learnings_list learnings_get
learnings_review_list learnings_review_get learnings_legacy_pending
context_list context_get context_search
jobs_get project_config_get
roles_list roles_get plugins_list agents_icons_list
""".split()
_MUTATIONS = """
owner_action_propose project_archive
project_create
tables_create tables_update tables_rows_write tables_history_retry tables_archive
data_uploads_upload
plans_set notes_create notes_register notes_update notes_delete
context_document_update context_topics_create context_topics_move context_notes_create
context_notes_move context_people_create context_people_update context_people_affiliation_set context_people_merge
assets_upload assets_update
assets_delete learnings_extract
agents_create
agents_update agents_deactivate permissions_set plugins_enable plugins_disable
project_config_update project_config_patch roles_publish plugins_publish shared_instructions_update
""".split()
_CONTEXT_READS = """
context_people_list context_people_get context_maps_get
""".split()
_OWNER = """
learnings_review learnings_edit
""".split()
_WORKERS = """
learnings_record_batch
""".split()

BUILTIN_CATALOG = (
    *(CatalogEntry(name, False, "read", frozenset({"dashboard"}), True)
      for name in ("document_history_get", "project_history_list")),
    CatalogEntry("learnings_decide", False, "records", frozenset({"mcp"})),
    # Retired: viewbox_place has no handler installed, so it is never offered or callable; the owner's dashboard has no
    # way to open a Viewbox board. The name stays declared because a role or saved profile may still name it, and a
    # permission map that names an operation the registry does not know is refused as a whole.
    CatalogEntry("viewbox_place", False, "records", frozenset({"mcp"})),
    # Retired the same way: the per-instruction Signoff tools. Agents file rules, corrections and lessons with
    # experience_observation_file instead; a role or saved permission map written before that may still name these.
    CatalogEntry("agentic_change_get", False, "read", frozenset({"mcp"})),
    *(CatalogEntry(name, False, "compound", frozenset({"mcp"})) for name in ("agentic_change_propose", "agentic_change_reconcile")),
    # Retired the same way: side chats and the pinned-threads row of Focus are removed as features. The private owner
    # threads stay on their records; a role or saved permission map written before the removal may still name these.
    *(CatalogEntry(name, False, "records", frozenset({"dashboard", "worker"}))
      for name in ("side_chats_create", "side_chats_rename", "side_chats_close")),
    # Retired the same way: the Learning Applier's report of the owner's conversations and the tool that opened one entry of
    # it. The Trace (trace_overview, trace_read, trace_open, trace_search) replaces them; a role or saved permission map may
    # still name the old tools.
    *(CatalogEntry(name, False, "read", frozenset({"mcp"})) for name in ("experience_conversations", "experience_message_get")),
    CatalogEntry("thread_pins_list", False, "read", frozenset({"mcp"})),
    CatalogEntry("thread_pins_set", False, "records", frozenset({"mcp"})),
    CatalogEntry("focus_get", False, "read", frozenset({"dashboard"})),
    *(CatalogEntry(name, False, "records", frozenset({"dashboard"})) for name in ("focus_present", "focus_edit", "focus_move", "focus_set_archived", "focus_reply", "focus_show", "focus_clear", "focus_browser_input")),
    CatalogEntry("working_memory_update", False, "compound"),
    CatalogEntry("agent_work_update", False, "records"),
    CatalogEntry("environment_list", False, "read", frozenset({"mcp", "dashboard"})),
    CatalogEntry("environment_get", False, "read", frozenset({"mcp", "dashboard"})),
    CatalogEntry("environment_set", True, "compound", frozenset({"mcp", "dashboard"})),
    CatalogEntry("browser_turn", False, "records", frozenset({"mcp"})),  # Descriptor installed by the MCP bridge.
    CatalogEntry("agent_browser_manage", False, "records", frozenset({"mcp"})),  # Descriptor installed by the MCP bridge.
    CatalogEntry("website_sign_in", False, "records", frozenset({"mcp"})),  # Descriptor installed by the MCP bridge.
    # Ordubashy's presentation of existing records in Chat; a read that returns at once and changes nothing.
    CatalogEntry("request_user_input", False, "read", frozenset({"mcp"})),
    *(CatalogEntry(name, False, "records") for name in ("management_route", "management_message_send", "management_resolve")),
    *MUTATION_ENTRIES,
    *READ_ENTRIES,
    *(CatalogEntry(name, False, "read") for name in ("management_list", "management_get")),
    CatalogEntry("management_coordinator_set", False, "records", frozenset({"dashboard", "worker"}), True),
    *(CatalogEntry(name, False, kind) for name, kind in (("owner_conversation_get", "read"), ("owner_conversation_send", "records"))),
    # Owner-directed code sessions only; registered agents keep their managed bootstrap.
    CatalogEntry("owner_session_bootstrap", False, "read", frozenset({"mcp"})),
    CatalogEntry("owner_conversations_list", False, "read", frozenset({"dashboard", "worker"}), True),
    CatalogEntry("owner_conversation_related", False, "read", frozenset({"dashboard", "worker"}), True),
    CatalogEntry("owner_conversation_peers", False, "read", frozenset({"dashboard", "worker"}), True),
    CatalogEntry("owner_conversation_mark_read", False, "records", frozenset({"dashboard", "worker"}), True),
    # Project records: one existing Project's inventory, neutral references and explicit cross-scope links. The
    # handler adds the owner/configured-Ordubashy identity gate and the Project's current reach to every call.
    *(CatalogEntry(name, False, kind) for name, kind in (
        ("project_record_get", "read"), ("project_items_list", "read"), ("project_items_candidates", "read"),
        ("project_item_get", "read"), ("project_items_link", "records"), ("project_items_unlink", "records"),
        ("project_move", "records"))),
    # Move to project: destination listing, the read-only preview and the one atomic relocation of Tasks with their descendants.
    # The handler adds the owner/configured-Ordubashy identity gate and the source and destination Task authority to every call.
    *(CatalogEntry(name, False, kind) for name, kind in (
        ("tasks_move_targets", "read"), ("tasks_move_to_project_preview", "read"), ("tasks_move_to_project", "records"),
        ("tables_move_to_project_preview", "read"), ("tables_move_to_project", "records"),
        ("notes_move_to_project_preview", "read"), ("notes_move_to_project", "records"))),
    # One record's authorized activity: the Domain's local activity merged with its directly linked sources (host-owned).
    CatalogEntry("crm_activity_list", False, "read"),
    # Narrow owner/Ordubashy read of the owner's stored Project reminders; the shared reminders_* operations own writes and delivery.
    CatalogEntry("owner_reminders_list", False, "read", frozenset({"dashboard", "worker"})),
    *BROADCAST_READ_ENTRIES,
    CatalogEntry("learnings_intake_status", False, "read", frozenset({"dashboard", "worker"}), True),
    *(CatalogEntry(name, False, "read", frozenset({"mcp"})) for name in ("journal_entries_list", "journal_entry_get")),
    CatalogEntry("project_restore", False, "records", frozenset({"dashboard"}), True),
    CatalogEntry("project_archived_list", False, "read", frozenset({"dashboard"}), True),
    *(CatalogEntry(name, False, "read") for name in _READS),
    *(CatalogEntry(name, True, "records") for name in _MUTATIONS),
    *(CatalogEntry(name, False, "read", frozenset({"dashboard", "worker"})) for name in _CONTEXT_READS),
    *(CatalogEntry(name, False, "records", frozenset({"dashboard", "worker"}), True) for name in _OWNER),
    # Private provider calendars, exposed only with the explicit calendar grant.
    *(CatalogEntry(name, False, "read", frozenset({"mcp", "dashboard"})) for name in
      ("calendar_calendars_list", "calendar_events_list", "calendar_event_get")),
    *(CatalogEntry(name, False, "compound", frozenset({"mcp", "dashboard"})) for name in
      ("calendar_event_create", "calendar_event_update", "calendar_event_delete", "calendar_event_respond")),
    CatalogEntry("calendar_event_invite", True, "compound", frozenset({"mcp"})),
    CatalogEntry("expert_message_send", True, "records", frozenset({"mcp"})),
    # Legacy reminder alias remains available independently of an owner delivery connector.
    CatalogEntry("owner_reminder", False, "records", frozenset({"mcp", "dashboard"})),
    # Shared reminders for the owner, Ordubashy and other registered agents; owner_reminder and owner_reminders_list are thin wrappers.
    *(CatalogEntry(name, False, kind, frozenset({"mcp", "dashboard", "worker"})) for name, kind in (
        ("reminders_create", "records"), ("reminders_get", "read"), ("reminders_list", "read"), ("reminders_update", "records"),
        ("reminders_snooze", "records"), ("reminders_dismiss", "records"), ("reminders_cancel", "records"))),
    *(CatalogEntry(name, True, "records", frozenset({"worker"})) for name in _WORKERS),
)


# The host's own operations whose successful result proves the change was made (``CatalogEntry.proof``).
_PROOF = frozenset("""
calendar_event_create calendar_event_update calendar_event_delete calendar_event_respond calendar_event_invite
tasks_move_to_project
project_create project_config_update project_config_patch project_move project_archive
notes_create notes_update notes_delete notes_move_to_project
tables_create tables_update tables_rows_write tables_archive tables_move_to_project
assets_upload assets_update assets_delete
reminders_create reminders_update reminders_cancel
agents_create agents_update agents_deactivate
permissions_set environment_set
roles_publish shared_instructions_update
plugins_enable plugins_disable plugins_publish
""".split())
BUILTIN_CATALOG = tuple(replace(entry, proof=True) if entry.name in _PROOF else entry for entry in BUILTIN_CATALOG)


def add_extension_hooks(registry, *, capabilities=(), policy_rules=None, operation_guidance=None, global_discovery=()):
    """Add what extensions give to the four lookups the registry's readers use: the extra global capabilities, the policy
    rules and the operation guidance by operation, and the operations whose Global scope is judged on its own. What is
    added joins what the registry already has; each lookup stays an immutable value, replaced by a new one. A registry
    that has none yet starts from empty ones. Used for today's selection when the registry is built, and for each
    contract extension once its install succeeded."""
    registry.extension_global_capabilities = frozenset(getattr(registry, "extension_global_capabilities", ())) | frozenset(capabilities)
    registry.extension_policy_rules = MappingProxyType({**getattr(registry, "extension_policy_rules", {}), **dict(policy_rules or {})})
    registry.extension_operation_guidance = MappingProxyType(
        {**getattr(registry, "extension_operation_guidance", {}), **dict(operation_guidance or {})})
    registry.extension_global_discovery = frozenset(getattr(registry, "extension_global_discovery", ())) | frozenset(global_discovery)


def builtin_registry(extensions=NO_EXTENSIONS) -> OperationRegistry:
    """The open registry: the host's and the engine's metadata plus that of the selected extensions. An extension's
    metadata may not replace a core entry, and its handlers are installed later by the extension itself."""
    from qorqut_operations.application.batches import descriptor
    contributed = tuple(entry for contribution in extensions.catalog() for entry in contribution.entries)
    host = {entry.name for entry in (*BUILTIN_CATALOG, *contributed)}
    shared = sorted(host & {entry.name for entry in ENGINE_ENTRIES})
    if shared:
        raise ValueError("Operation metadata is declared by both the host and the Operations engine: " + ", ".join(shared))
    taken = sorted({entry.name for entry in contributed} & {entry.name for entry in (*BUILTIN_CATALOG, *ENGINE_ENTRIES)})
    if taken or len({entry.name for entry in contributed}) != len(contributed):
        raise ValueError("An extension may not redeclare operation metadata: " + ", ".join(taken))
    registry = OperationRegistry((*BUILTIN_CATALOG, *ENGINE_ENTRIES, *contributed))
    from qorqut.agents.models import GLOBAL_CAPABILITIES
    if extensions.global_capabilities & GLOBAL_CAPABILITIES:
        raise ValueError("An extension may not redeclare a core capability")
    add_extension_hooks(registry, capabilities=extensions.global_capabilities, policy_rules=extensions.policy_rules,
                        operation_guidance=extensions.operation_guidance, global_discovery=extensions.global_discovery_operations)
    registry.register(descriptor())
    return registry


def install_contribution(registry: OperationRegistry, contribution: CatalogContribution) -> CatalogContribution:
    """Install one engine catalog contribution on the open registry: its metadata must equal what was declared and
    each handler is registered once. Registration ends when the runtime freezes the registry."""
    if type(contribution) is not CatalogContribution:
        raise ValueError("Only typed catalog contributions made by trusted assembly code can be installed")
    for entry in contribution.entries:
        registry.declare(entry)
    for descriptor in contribution.descriptors:
        registry.register(descriptor)
    return contribution
