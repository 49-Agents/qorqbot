from types import MappingProxyType

from qorqut_context.integration.registration import CONTEXT_ENTRIES
from qorqut_operations.actions import ACTION_ENTRIES
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry, OperationRegistry
from qorqut_operations.crm import CATALOG_ENTRIES as CRM_ENTRIES
from qorqut_operations.inbox.catalog import BROADCAST_READ_ENTRIES, MUTATION_ENTRIES, READ_ENTRIES
from qorqut_operations.relationships.operations import RELATIONSHIP_ENTRIES
from qorqut_operations.signoffs.service import SIGNOFF_ENTRIES
from qorqut_operations.tags import TAG_ENTRIES
from qorqut_operations.tasks import TASK_ENTRIES

from qorqut.extensions import NO_EXTENSIONS

ENGINE_ENTRIES = (*SIGNOFF_ENTRIES, *RELATIONSHIP_ENTRIES, *TAG_ENTRIES, *TASK_ENTRIES, *ACTION_ENTRIES,
                  *CRM_ENTRIES, *CONTEXT_ENTRIES)

_MCP = frozenset({"mcp"})
_DASHBOARD = frozenset({"dashboard"})
_AGENT_OR_DASHBOARD = _MCP | _DASHBOARD
_DASHBOARD_OR_WORKER = frozenset({"dashboard", "worker"})
# A successful result of these proves that the change was made.
_PROOF = frozenset("""
calendar_event_create calendar_event_update calendar_event_delete calendar_event_respond calendar_event_invite
tasks_move_to_project project_create project_config_update project_config_patch project_move project_archive
notes_create notes_update notes_delete notes_move_to_project
tables_create tables_update tables_rows_write tables_archive tables_move_to_project
assets_upload assets_update assets_delete agents_update agents_deactivate permissions_set environment_set
roles_publish shared_instructions_update plugins_enable plugins_disable plugins_publish
""".split())


def _entries(names, supports_signoff, effect_kind, *exposure_and_owner_only):
    return (CatalogEntry(name, supports_signoff, effect_kind, *exposure_and_owner_only, proof=name in _PROOF)
            for name in names.split())


# Names without a handler stay declared: a stored permission map that names an unknown operation is refused as a whole.
BUILTIN_CATALOG = (
    *_entries("document_history_get project_history_list", False, "read", _DASHBOARD, True),
    *_entries("learnings_decide", False, "records", _MCP),
    *_entries("agentic_change_get", False, "read", _MCP),
    *_entries("agentic_change_propose agentic_change_reconcile", False, "compound", _MCP),
    *_entries("side_chats_create side_chats_rename side_chats_close", False, "records", _DASHBOARD_OR_WORKER),
    *_entries("experience_conversations experience_message_get thread_pins_list", False, "read", _MCP),
    *_entries("thread_pins_set", False, "records", _MCP),
    *_entries("focus_get", False, "read", _DASHBOARD),
    *_entries("focus_present focus_edit focus_move focus_set_archived focus_reply focus_show focus_clear "
              "focus_browser_input", False, "records", _DASHBOARD),
    *_entries("working_memory_update", False, "compound"),
    *_entries("agent_work_update", False, "records"),
    *_entries("environment_list environment_get", False, "read", _AGENT_OR_DASHBOARD),
    *_entries("environment_set", True, "compound", _AGENT_OR_DASHBOARD),
    *_entries("browser_turn agent_browser_manage website_sign_in", False, "records", _MCP),
    *_entries("request_user_input", False, "read", _MCP),
    *_entries("management_route management_message_send management_resolve", False, "records"),
    *MUTATION_ENTRIES,
    *READ_ENTRIES,
    *_entries("management_list management_get", False, "read"),
    *_entries("management_coordinator_set", False, "records", _DASHBOARD_OR_WORKER, True),
    *_entries("owner_conversation_get", False, "read"),
    *_entries("owner_conversation_send", False, "records"),
    *_entries("owner_session_bootstrap", False, "read", _MCP),
    *_entries("owner_conversations_list owner_conversation_related owner_conversation_peers", False, "read",
              _DASHBOARD_OR_WORKER, True),
    *_entries("owner_conversation_mark_read", False, "records", _DASHBOARD_OR_WORKER, True),
    *_entries("project_record_get project_items_list project_items_candidates project_item_get", False, "read"),
    *_entries("project_items_link project_items_unlink project_move", False, "records"),
    *_entries("tasks_move_targets tasks_move_to_project_preview", False, "read"),
    *_entries("tasks_move_to_project", False, "records"),
    *_entries("tables_move_to_project_preview", False, "read"),
    *_entries("tables_move_to_project", False, "records"),
    *_entries("notes_move_to_project_preview", False, "read"),
    *_entries("notes_move_to_project", False, "records"),
    *_entries("crm_activity_list", False, "read"),
    *BROADCAST_READ_ENTRIES,
    *_entries("learnings_intake_status", False, "read", _DASHBOARD_OR_WORKER, True),
    *_entries("journal_entries_list journal_entry_get", False, "read", _MCP),
    *_entries("project_restore", False, "records", _DASHBOARD, True),
    *_entries("project_archived_list", False, "read", _DASHBOARD, True),
    *_entries("""
project_progress_get project_briefing files_link dashboard_summary_get global_progress_get
working_memory_get agent_context_get agent_runtime_get operations_describe agents_activity_list
tables_list tables_get tables_rows_list tables_history data_uploads_list data_uploads_get
agent_config_get agents_list agents_get permissions_get plans_list plans_get notes_list notes_get
assets_list assets_get content_list content_get learnings_list learnings_get
learnings_review_list learnings_review_get learnings_legacy_pending
context_list context_get context_search jobs_get project_config_get
roles_list roles_get plugins_list agents_icons_list
""", False, "read"),
    *_entries("""
owner_action_propose project_archive project_create
tables_create tables_update tables_rows_write tables_history_retry tables_archive data_uploads_upload
plans_set notes_create notes_register notes_update notes_delete
context_document_update context_topics_create context_topics_move context_notes_create
context_notes_move context_people_create context_people_update context_people_affiliation_set context_people_merge
assets_upload assets_update assets_delete learnings_extract
agents_update agents_deactivate permissions_set plugins_enable plugins_disable
project_config_update project_config_patch roles_publish plugins_publish shared_instructions_update
""", True, "records"),
    *_entries("context_people_list context_people_get context_maps_get", False, "read", _DASHBOARD_OR_WORKER),
    *_entries("learnings_review learnings_edit", False, "records", _DASHBOARD_OR_WORKER, True),
    *_entries("calendar_calendars_list calendar_events_list calendar_event_get", False, "read", _AGENT_OR_DASHBOARD),
    *_entries("calendar_event_create calendar_event_update calendar_event_delete calendar_event_respond", False,
              "compound", _AGENT_OR_DASHBOARD),
    *_entries("calendar_event_invite", True, "compound", _MCP),
    # skill_rule_set is retired: preference_set under its old name, kept so Signoffs made with it stay readable.
    *_entries("expert_message_send preference_set skill_rule_set", True, "records", _MCP),
    *_entries("learnings_record_batch", True, "records", frozenset({"worker"})),
)


def add_extension_hooks(registry, *, capabilities=(), policy_rules=None, operation_guidance=None, global_discovery=()):
    """Joins what extensions add to the registry's lookups; each lookup is replaced by a new immutable value."""
    for attribute, added in (("extension_global_capabilities", capabilities), ("extension_global_discovery", global_discovery)):
        setattr(registry, attribute, frozenset(getattr(registry, attribute, ())).union(added))
    for attribute, added in (("extension_policy_rules", policy_rules), ("extension_operation_guidance", operation_guidance)):
        setattr(registry, attribute, MappingProxyType({**getattr(registry, attribute, {}), **dict(added or {})}))


def builtin_registry(extensions=NO_EXTENSIONS) -> OperationRegistry:
    """The open registry of all metadata; handlers are installed afterwards."""
    from qorqut_operations.application.batches import descriptor
    contributed = [entry for contribution in extensions.catalog() for entry in contribution.entries]
    host, engine, added = ({entry.name for entry in entries} for entries in (BUILTIN_CATALOG, ENGINE_ENTRIES, contributed))
    if shared := sorted((host | added) & engine):
        raise ValueError("Operation metadata is declared by both the host and the Operations engine: " + ", ".join(shared))
    taken = sorted(added & host)
    if taken or len(added) != len(contributed):
        raise ValueError("An extension may not redeclare operation metadata: " + ", ".join(taken))
    registry = OperationRegistry((*BUILTIN_CATALOG, *ENGINE_ENTRIES, *contributed))
    from qorqut.agents.models import GLOBAL_CAPABILITIES
    if extensions.global_capabilities & GLOBAL_CAPABILITIES:
        raise ValueError("An extension may not redeclare a core capability")
    add_extension_hooks(registry, capabilities=extensions.global_capabilities, policy_rules=extensions.policy_rules,
                        operation_guidance=extensions.operation_guidance,
                        global_discovery=extensions.global_discovery_operations)
    registry.register(descriptor())
    return registry


def install_contribution(registry: OperationRegistry, contribution: CatalogContribution) -> CatalogContribution:
    if type(contribution) is not CatalogContribution:
        raise ValueError("Only typed catalog contributions made by trusted assembly code can be installed")
    for entry in contribution.entries:
        registry.declare(entry)
    for descriptor in contribution.descriptors:
        registry.register(descriptor)
    return contribution
