# Another tool searches this file line by line: the literal operation sets, the provenance strings in double quotes and
# the Watcher's PolicyDecision(...) texts stay as they are written, each whole on one line.
import threading

from qorqut_context.integration.registration import personal_rule, question_rule, shared_read_decision
from qorqut_operations.contracts import DomainError, PolicyDecision
from qorqut_operations.inbox.policy import INBOX_OPERATIONS
from qorqut_operations.policy.rules import PolicyRules, resolve_operation_policy as evaluate
from qorqut_operations.projects.archive import archive_approval_rule
from qorqut_operations.tables import GLOBAL_TABLE_OPERATIONS, global_tables

from qorqut import spend_approval
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE, WATCHER_ROLE, WORKER_ROLES
from qorqut.extensions import owner_sends_decision


def _names(text):
    return frozenset(text.split())


READS_AS_TASK = frozenset({"tasks_notes_list", "tasks_thread_get", "tasks_associated_records"})
PROJECT_OPERATIONS = frozenset({
    "project_record_get", "project_items_list", "project_items_candidates", "project_item_get", "project_items_link",
    "project_items_unlink", "project_move", "tasks_move_targets", "tasks_move_to_project_preview",
    "tasks_move_to_project", "tables_move_to_project_preview", "tables_move_to_project",
    "notes_move_to_project_preview", "notes_move_to_project"})
WORKSPACE_OPERATIONS = frozenset({
    "workspace_types", "workspace_get", "workspace_present", "workspace_select", "workspace_attention"})
# Allowed by default; the handlers of many of these admit only the owner, the coordinator or the caller's own records.
CORE_DEFAULT_ALLOWED = frozenset({
    "extensions_list", "extensions_setup", "extensions_switch", "environment_list", "operations_batch",
    "operations_describe", "agent_runtime_get", "agent_context_get", "agents_activity_list", "agent_work_update",
    "project_briefing", "files_link", "agentic_access", "records_health", "records_reconcile",
    "conversation_history_search", "conversation_history_get", "work_review_get", "timeline_get", "settings_get",
    "settings_set", "documents_health", "preferences_list"})

# An operation is never decided more freely than the one it builds on.
_PREREQUISITES = {
    "crm_entries_list": "tables_rows_list", "crm_entries_add": "tables_rows_write",
    "crm_entries_update": "tables_rows_write", "crm_entries_remove": "tables_rows_write",
    "tables_thread_get": "tables_get", "tables_follow": "tables_get", "tables_comment": "tables_rows_write",
    "crm_activity_list": "tasks_get", "crm_activity_record": "tasks_comment"}
STRENGTH = {"allow": 0, "signoff": 1, "deny": 2}
# Judged differently at Global than in a project.
GLOBAL_DISCOVERY_OPERATIONS = GLOBAL_TABLE_OPERATIONS | {
    name for name, base in _PREREQUISITES.items() if base in GLOBAL_TABLE_OPERATIONS}

ORDUBASHY_SETTINGS = _names("settings_get settings_set")
CORE_OWNER_SENDS = _names("calendar_event_invite")
EXTENSION_DOWNLOADS = _names("extensions_install extensions_remove")
TRACE_READS = _names("trace_overview trace_read trace_open trace_search instruction_at")
EXPERIENCE_WORK = TRACE_READS | _names("""
    experience_run_finish experience_tool_problems experience_tool_patterns experience_observations_submit
    experience_classes_list experience_class_add agentic_delta_proposal_submit agentic_delta_proposal_revise flare_close""")
EXPERIENCE_READS = _names("""
    experience_run_get experience_run_request experience_clusters_list experience_cluster_get
    agentic_delta_proposals_list agentic_delta_proposal_get flares_list flare_get preferences_list""")
EXPERIENCE_FILING = _names("experience_observation_file")
EXPERIENCE_RULE_CHECK = "experience_rule_check"
# ``preference_set`` under its old name: its descriptor stays for the Signoffs made with it and refuses every call.
RETIRED_PREFERENCE_SET = "skill_rule_set"
# Staged by the host as an agent's proposal, or retired and kept for history: never offered to an agent as a tool.
HOST_STAGED_OPERATIONS = frozenset({EXPERIENCE_RULE_CHECK, spend_approval.OPERATION, RETIRED_PREFERENCE_SET})
WATCHER_WORK = _names("""
    watcher_run_get watcher_window_read watcher_promises_list watcher_stalled_list watcher_ask_check watcher_report_send""")
# Reads that the coordinator's route would give the Watcher although their handlers refuse its role.
WATCHER_HANDLER_REFUSED = _names("""
    conversation_history_get conversation_history_search documents_health preferences_list records_health work_review_get
    project_record_get project_items_list project_items_candidates project_item_get tasks_move_targets
    tasks_move_to_project_preview tables_move_to_project_preview notes_move_to_project_preview owner_conversation_get
    tasks_records_list settings_get tasks_overview journal_entries_list journal_entry_get attention_get todo_get
    extensions_list experience_run_get experience_clusters_list experience_cluster_get agentic_delta_proposals_list
    agentic_delta_proposal_get flares_list flare_get workflow_run_get workflow_runs_list overseer_application_get
    overseer_application_recovery_status overseer_delta_get overseer_deltas_list overseer_due_get overseer_due_list
    overseer_episode_get overseer_evidence_list overseer_outside_delta_get overseer_outside_deltas_list
    overseer_owner_request_get overseer_owner_requests_list overseer_proposals_list""")
WORKER_NOTE_OPERATIONS = _names("notes_get notes_list notes_create notes_update notes_register")
WORKER_NOTE_ROLES = WORKER_ROLES | {SESSION_ROLE}
WORKFLOW_RUN_REQUESTS = _names("workflow_run_request workflow_runs_list workflow_run_cancel")
WORKFLOW_RUN_READS = _names("workflow_run_get")
WORKFLOW_RUN_FINISH = _names("workflow_run_finish")
WORKFLOW_RUN_STEPS = _names("workflow_step_done workflow_run_supply")
WORKFLOW_RUN_DECISIONS = _names("workflow_step_confirm workflow_step_skip")
SCHEDULES_SIGNOFF = _names("schedules_session_set schedules_script_set")
_SCHEDULES_RECIPIENT = _names("schedules_message_snooze schedules_message_dismiss")
SCHEDULES_DIRECT = _SCHEDULES_RECIPIENT | _names("""
    schedules_message_set schedules_pause schedules_remove schedules_run_now schedules_tasks_set schedules_list
    schedules_get schedules_history schedules_script_stop schedules_script_costs schedules_preview""")
SCHEDULES_OPERATIONS = SCHEDULES_SIGNOFF | SCHEDULES_DIRECT
SESSION_MANAGER_OPERATIONS = _names("""
    sessions_start sessions_wait sessions_send sessions_stop sessions_list sessions_get sessions_model_set
    sessions_type_save sessions_types_list""")
SESSION_SIGNOFF_OPERATIONS = _names("sessions_type_save")
SESSION_MESSAGE_OPERATIONS = _names("agents_message_send agents_messages_list agents_message_recipients")
# What the coordinator's owner parity does not reach: the Learning Applier's pipeline, the learnings (the owner's wishes
# reach the coordinator as preferences), the channel to itself, and what belongs to the owner's own sessions and dashboard.
ORDUBASHY_WITHHELD = _names("""
    learnings_legacy_pending learnings_review_get learnings_review_list learnings_extract learnings_get learnings_list
    management_message_send owner_session_bootstrap project_progress_get global_progress_get""")

_SESSION_GUARD = threading.local()


def _deny(provenance):
    return PolicyDecision("deny", provenance)


def _unless_denied(name, defaults, overrides, eligible, refusal, provenance, mode="allow"):
    if eligible and "deny" not in (defaults.get(name), overrides.get(name)):
        return PolicyDecision(mode, provenance)
    return _deny(refusal)


def _if_known(read):
    try:
        return read()
    except DomainError:
        return None


def _sessions(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in SESSION_MANAGER_OPERATIONS:
        return _unless_denied(name, defaults, overrides, role_id == ORDUBASHY_ROLE, "sessions_manager_only",
                              "sessions_manager", "signoff" if name in SESSION_SIGNOFF_OPERATIONS else "allow")
    if name in ("session_report", "public_act_check"):
        return PolicyDecision("allow" if role_id == SESSION_ROLE else "deny", "sessions_report_role")
    if role_id != SESSION_ROLE:
        return None
    if name in SESSION_MESSAGE_OPERATIONS:
        return PolicyDecision("deny", "sessions_restricted", {
            "refusal": "A session reports to its manager with session_report (done, question or blocked); "
                       "it cannot send agent messages."})
    if name.startswith(("signoffs_", "focus_", "telegram_", "agents_", "todo_", "schedules_message_", "broadcast")) or name in {
            "inbox_subscribe", "inbox_unsubscribe", "tasks_complete", "owner_conversation_send", "owner_action_propose",
            "management_route", "management_message_send", spend_approval.OPERATION}:
        return _deny("sessions_restricted")
    # A session never raises an owner card, so what the other rules would hold for Signoff is refused.
    if not getattr(_SESSION_GUARD, "inside", False):
        _SESSION_GUARD.inside = True
        try:
            held = resolve(name, scope).mode == "signoff"
        finally:
            _SESSION_GUARD.inside = False
        if held:
            return _deny("sessions_no_signoff")


def _watcher(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in WATCHER_WORK:
        if role_id == WATCHER_ROLE:
            return PolicyDecision("allow", "watcher_work")
        return _deny("watcher_work_role")
    if role_id != WATCHER_ROLE:
        return None
    if name == "request_user_input":
        return _deny("watcher_no_owner_contact")
    if name in WATCHER_HANDLER_REFUSED:
        return _deny("watcher_handler_refused")
    if name in SCHEDULES_OPERATIONS:
        if name in {"schedules_list", "schedules_get"}:
            return PolicyDecision("allow", "watcher_schedule_read")
        return _deny("watcher_schedules_read_only")
    if name == spend_approval.OPERATION:  # decided by its own rule, placed before this one
        return None
    metadata = registry.metadata(name)
    if metadata.effect_kind != "read":
        return _deny("watcher_read_only")
    if _if_known(lambda: registry.required_plugin_for(name)) is not None:
        return _deny("watcher_core_only")
    if name in TRACE_READS:
        return PolicyDecision("allow", "watcher_trace_read")
    if "mcp" in metadata.exposure and name not in ORDUBASHY_WITHHELD and resolve_operation_policy(
            name, defaults, overrides, registry, role_id=ORDUBASHY_ROLE, scope=scope).mode == "allow":
        return PolicyDecision("allow", "watcher_ordubashy_read")
    return _deny("watcher_not_allowed")


def _experts_and_preferences(name, defaults, overrides, registry, *, role_id, scope, resolve):
    proposed = "signoff" if role_id == ORDUBASHY_ROLE else "deny"
    # A preference is the owner's decision, so this precedes the Expert map: nothing takes the Signoff away.
    if name in ("preference_set", RETIRED_PREFERENCE_SET):
        return PolicyDecision(proposed, "preference_owner_approval")
    if role_id == "expert":
        # The defaults of an Expert are its class's own map of group tools.
        message = name == "agents_message_send"
        if scope == "global" and not message and defaults.get(name) in ("allow", "signoff"):
            return PolicyDecision(defaults[name], "expert_group_tool")
        return PolicyDecision("allow" if message and scope == "global" else "deny", "expert_message_only")
    if name == "expert_message_send":
        return PolicyDecision(proposed, "expert_message_owner_approval")


def _owner_sends(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in CORE_OWNER_SENDS:
        return owner_sends_decision(role_id)


def _extension_policy(name, defaults, overrides, registry, **scope):
    rule = getattr(registry, "extension_policy_rules", {}).get(name)
    return rule(name, defaults, overrides, registry, **scope) if rule else None


def _user_input(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "request_user_input" and role_id not in (ORDUBASHY_ROLE, LEARNING_APPLIER_ROLE):
        return _deny("user_input_ordubashy_only")


def _ordubashy_reads(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if role_id == ORDUBASHY_ROLE:
        return None
    if name == "conversation_history_search" or (
            # Its handler gives a worker the owner's messages in that worker's own chat.
            name == "conversation_history_get" and role_id not in WORKER_ROLES):
        return _deny("conversation_history_ordubashy_only")
    if name in ORDUBASHY_SETTINGS:
        return _deny("owner_settings_ordubashy_only")
    if name in {"extensions_setup", "extensions_switch"}:
        return _deny("extension_changes_ordubashy_only")
    if name == "extensions_list" and role_id != LEARNING_APPLIER_ROLE:
        return _deny("extension_list_ordubashy_and_applier_only")


def _experience(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "flare_raise" or name in EXPERIENCE_FILING:
        return _unless_denied(name, defaults, overrides, True, "experience_filing_denied", "experience_filing")
    if name == EXPERIENCE_RULE_CHECK:
        return PolicyDecision("signoff", "experience_rule_check_owner")
    if name in TRACE_READS:
        other = WATCHER_ROLE
    elif name in EXPERIENCE_WORK:
        other = LEARNING_APPLIER_ROLE
    elif name in EXPERIENCE_READS:
        other = ORDUBASHY_ROLE
    else:
        return None
    return _unless_denied(name, defaults, overrides, role_id in (LEARNING_APPLIER_ROLE, other),
                          "experience_workflow_role", "experience_workflow")


def _workflow_runs(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in WORKFLOW_RUN_REQUESTS | WORKFLOW_RUN_DECISIONS:
        roles = (ORDUBASHY_ROLE,)
    elif name in WORKFLOW_RUN_READS | WORKFLOW_RUN_STEPS | WORKFLOW_RUN_FINISH:
        roles = (ORDUBASHY_ROLE, SESSION_ROLE, LEARNING_APPLIER_ROLE)
    else:
        return None
    return _unless_denied(name, defaults, overrides, role_id in roles, "workflow_run_role", "workflow_run")


def _schedules(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in _SCHEDULES_RECIPIENT:
        eligible = role_id not in (None, SESSION_ROLE, LEARNING_APPLIER_ROLE, WATCHER_ROLE)
        mode, provenance = "allow", "schedules_recipient"
    elif name in SCHEDULES_OPERATIONS and role_id == ORDUBASHY_ROLE or name in {"schedules_message_set", "schedules_run_now"}:
        eligible = role_id == ORDUBASHY_ROLE
        mode, provenance = (("signoff", "schedules_owner_approval") if name in SCHEDULES_SIGNOFF else
                            ("allow", "schedules_ordubashy"))
    else:
        return None
    return _unless_denied(name, defaults, overrides, eligible, "schedules_role_denied", provenance, mode)


def _prerequisites(name, defaults, overrides, registry, *, role_id, scope, resolve):
    base = _PREREQUISITES.get(name)
    if base is None:
        return None
    # ``resolve`` defaults to the project scope, which would judge a Global call by the project rule.
    decision = resolve(base, scope=scope)
    for modes, provenance in ((overrides, "agent_override"), (defaults, "role_default")):
        if name in modes:
            if STRENGTH[modes[name]] >= STRENGTH[decision.mode]:
                decision = PolicyDecision(modes[name], provenance)
            break
    if decision.mode == "signoff" and not registry.metadata(name).supports_signoff:
        return _deny("prerequisite_signoff_unsupported")
    return decision


def _owner_approvals(name, defaults, overrides, registry, *, role_id, scope, resolve):
    coordinator = role_id == ORDUBASHY_ROLE
    # A role file's own deny does not count for the first two.
    if name in {"agent_browser_manage", "website_sign_in"}:
        return _unless_denied(name, {}, overrides, coordinator, "browser_management_role",
                              "browser_management_owner_authority")
    if name in EXTENSION_DOWNLOADS:
        return _unless_denied(name, {}, overrides, coordinator, "extension_changes_ordubashy_only",
                              "extension_changes_owner_approval", "signoff")
    if name == "owner_action_propose":
        granted = coordinator and overrides.get(name, defaults.get(name, "deny")) != "deny"
        return PolicyDecision("signoff" if granted else "deny", "ordubashy_owner_approval")


def _role_tools(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "learnings_decide" and role_id != LEARNING_APPLIER_ROLE:
        return _deny("learning_applier_only")
    # The owner's standing grant: an override cannot take the note tools from a worker whose role grants them.
    if (name in WORKER_NOTE_OPERATIONS and role_id in WORKER_NOTE_ROLES and defaults.get(name) == "allow"
            and overrides.get(name) in ("deny", "signoff")):
        return PolicyDecision("allow", "worker_note_tools")
    context = {"role_id": role_id, "scope": scope, "resolve": resolve}
    return (question_rule(name, defaults, overrides, registry, **context, learning_applier_role=LEARNING_APPLIER_ROLE)
            or personal_rule(name, defaults, overrides, registry, **context, coordinator_role=ORDUBASHY_ROLE))


def _standing_defaults(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "signoffs_input_answer_delegated":
        return PolicyDecision("allow" if role_id == ORDUBASHY_ROLE else "deny", "management_delegated_input")
    if name in INBOX_OPERATIONS or name in PROJECT_OPERATIONS:
        return PolicyDecision("allow", "core_default")
    shared = shared_read_decision(name)
    if shared is not None:
        return shared
    if name in {"owner_conversation_get", "owner_conversation_send"} and scope == "project" and name not in defaults:
        return PolicyDecision("allow", "project_owner_channel")


def _fallback_defaults(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in {"signoffs_source_link", "signoffs_source_unlink"}:
        return resolve("signoffs_input_create")
    declared = _if_known(lambda: registry.get(name).default_mode)
    if declared is not None:
        return PolicyDecision(declared, "core_default")
    if name in WORKSPACE_OPERATIONS:
        from qorqut.workspaces import WORKSPACE_ROLES
        return PolicyDecision("allow" if role_id in WORKSPACE_ROLES else "deny", "workspace_role")
    if name in READS_AS_TASK or name == "tasks_follow":
        return resolve("tasks_get")
    same_as = {"actions_follow": "actions_get", "actions_thread_get": "actions_get", "tags_list": "tasks_get",
               "agents_icons_list": "agents_list"}.get(name)
    if same_as:
        return resolve(same_as)
    if name in CORE_DEFAULT_ALLOWED:
        return PolicyDecision("allow", "core_default")


def _ordubashy_parity(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if role_id == ORDUBASHY_ROLE and name not in ORDUBASHY_WITHHELD and "mcp" in registry.metadata(name).exposure:
        return PolicyDecision("allow", "ordubashy_owner_parity")


# The first rule that answers decides. Sessions come before every approval, the Watcher before every role-keyed rule, and
# the prerequisites before the blanket Global table rule.
HOST_POLICY_RULES = PolicyRules(
    before_override=(_sessions, spend_approval.policy_rule, _watcher, _experts_and_preferences, _owner_sends, _extension_policy,
                     _user_input, _ordubashy_reads, _experience, _workflow_runs, _schedules, _prerequisites, global_tables,
                     archive_approval_rule, _owner_approvals, _role_tools),
    after_override=(_standing_defaults,),
    after_default=(_fallback_defaults, _ordubashy_parity))


def resolve_operation_policy(operation_name, defaults, overrides, registry, *, role_id=None, scope="project"):
    return evaluate(operation_name, defaults, overrides, registry, rules=HOST_POLICY_RULES, role_id=role_id, scope=scope)
