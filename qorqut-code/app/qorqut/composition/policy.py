"""The retained v1 domain permission rules, contributed to the Operations policy evaluator as data.

The evaluator itself is ``qorqut_operations.policy``; nothing here resolves a decision on its own. The deployed v1
resolver interleaved these per-domain rules with the generic precedence steps, so they are placed in the three
phases of ``PolicyRules`` exactly where v1 evaluated them:

* ``before_override``: rules that decide before an agent's explicit override is consulted, either because they
  refuse it (selected extension roles, the restricted user-input presentation, the CRM and Table-discussion operations that
  may never exceed the existing operation they build on, Global table archive, Project archive, terminal control, owner-action
  proposals, ``learning-applier`` only operations, the Learning Applier-only Context question tools and the coordinator-only
  ``personal_set``, which both follow the caller's current ``context_edit`` decision, the Watcher's read-only rule set, and
  the worker note tools, which a worker always holds, so an override cannot deny them or hold them for
  signoff);
* ``after_override``: standing core defaults that sit between the explicit override and the role default;
* ``after_default``: core defaults that apply only when neither an override nor a role default names the operation, then
  the coordinator's owner parity: what is still undecided is allowed to ``ordubashy`` unless ``ORDUBASHY_WITHHELD`` names it.

``resolve`` is the evaluator's re-entry (``tasks_notes_list`` reads as ``tasks_get``, ``actions_thread_get`` as
``actions_get``, and so on). New mutations take no fallback: ``actions_correct``, ``actions_withdraw``, ``actions_comment``
and ``tags_create`` are denied until a role default or an override names them (to every role but the coordinator, whose
owner parity allows them). The human-owner and worker constraints stay in the evaluator's principal-aware resolver."""

from __future__ import annotations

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

READS_AS_TASK = frozenset({"tasks_notes_list", "tasks_thread_get", "tasks_associated_records"})
# Project records: one existing Project's inventory and explicit links. The handler itself admits only the installation
# owner and the exact active configured Ordubashy, so this standing default grants no other audience.
PROJECT_OPERATIONS = frozenset({"project_record_get", "project_items_list", "project_items_candidates",
                                "project_item_get", "project_items_link", "project_items_unlink",
                                # Subprojects: re-parenting a Project (the handler admits the same two identities).
                                "project_move",
                                # Move to project: the handler also rechecks the Task tools it stands on in both scopes.
                                "tasks_move_targets", "tasks_move_to_project_preview", "tasks_move_to_project",
                                "tables_move_to_project_preview", "tables_move_to_project",
                                "notes_move_to_project_preview", "notes_move_to_project"})
# CRM and Table-discussion operations and the existing operation whose decision each may never exceed. This is a
# prerequisite, not only a fallback: the new name's own override, else role default, else the prerequisite's mode is
# combined with the prerequisite's effective decision, strongest of deny > signoff > allow. An ``allow`` on the new name never
# lifts a denial or Signoff requirement of its prerequisite, and an explicit deny on the new name always wins. Comment
# authority on a Table is Table write authority (not Task comment, schema or archive authority); reading and following
# its discussion is Table read authority. ``crm_activity_record`` pins the Task and needs its comment authority.
CRM_PREREQUISITES = {
    "crm_entries_list": "tables_rows_list",
    "crm_entries_add": "tables_rows_write", "crm_entries_update": "tables_rows_write", "crm_entries_remove": "tables_rows_write",
    "tables_thread_get": "tables_get", "tables_follow": "tables_get",
    "tables_comment": "tables_rows_write",
    "crm_activity_list": "tasks_get",
    "crm_activity_record": "tasks_comment",
}
# The Table-based ones serve the Global Table namespace too, whose rule differs from the project one.
TABLE_PREREQUISITE_OPERATIONS = frozenset(name for name, base in CRM_PREREQUISITES.items() if base in GLOBAL_TABLE_OPERATIONS)
STRENGTH = {"allow": 0, "signoff": 1, "deny": 2}
# Operations whose Global rule differs from the project one, so effective-configuration discovery evaluates both scopes.
GLOBAL_DISCOVERY_OPERATIONS = GLOBAL_TABLE_OPERATIONS | TABLE_PREREQUISITE_OPERATIONS
WORKSPACE_OPERATIONS = frozenset({"workspace_types", "workspace_get", "workspace_present", "workspace_select",
                                  "workspace_attention"})
# project_briefing composes other reads, each authorized again for the caller.
# files_link only builds a link: a path is checked lexically and a document ID through the caller's own
# document read rules. Content is read solely by the owner's viewer, never through this grant.
# records_health and records_reconcile answer only the owner and the configured coordinator; each refuses everyone else.
# So does documents_health, the note folders' own drift read.
# So does work_review_get, what was done. conversation_history_search and conversation_history_get, the read of the
# conversation with the owner, are allowed here for Ordubashy only: ``_ordubashy_reads`` refuses every other role
# before a role file or an override is looked at, and the handler still proves the exact configured Ordubashy. The one
# exception is conversation_history_get for a worker: the handler returns only the owner's messages in its own chat.
# So does timeline_get, the timelines of Tasks and Projects: the reader needs the ordinary read of the item. timeline_file
# is not here: it declares its own standing mode (allow: filed at once) and the handler admits only the coordinator in person.
# Nor is timeline_file_answer: it declares allow (the owner's own answer to a question Signoff) and admits only the coordinator.
# settings_get and settings_set, the owner's Settings page as tools: the handler admits only the configured coordinator in
# person and changes a setting through the function behind the owner's own route, so that function's checks still apply.
# extensions_list, extensions_setup and extensions_switch, the installed extensions: Ordubashy's, and the list also the
# Learning Applier's; ``_ordubashy_reads`` refuses every other role and each handler proves the caller in person.
CORE_DEFAULT_ALLOWED = frozenset({"extensions_list", "extensions_setup", "extensions_switch", "environment_list", "operations_batch", "operations_describe", "agent_runtime_get",
                                  "agent_context_get",
                                  "agents_activity_list", "agent_work_update", "project_briefing", "files_link", "agentic_access",
                                  "records_health", "records_reconcile", "conversation_history_search",
                                  "conversation_history_get",
                                  "work_review_get", "timeline_get",
                                  "settings_get", "settings_set", "documents_health", "preferences_list"})
# What the owner and the agents wrote to each other, across every chat and thread.
ORDUBASHY_READS = frozenset({"conversation_history_search", "conversation_history_get"})
# Of those, what a worker may call for the owner's messages to itself.
WORKER_OWN_READS = frozenset({"conversation_history_get"})
# The owner's Settings page as tools, Ordubashy's alone in the same way: no other role sees or calls them.
ORDUBASHY_SETTINGS = frozenset({"settings_get", "settings_set"})
# The installed extensions: setting one up and switching it are Ordubashy's alone; the list is also the Learning Applier's.
EXTENSION_CHANGES = frozenset({"extensions_setup", "extensions_switch"})
EXTENSION_READS = frozenset({"extensions_list"})
# The experience extraction and the review and application (``qorqut.experience``): the tools of a run, and the reads.
# The Trace read tools (``qorqut.trace.tools``) and ``instruction_at`` (``qorqut.trace.instructions``) are the Learning
# Applier's and the Watcher's alone in the same way. ``experience_conversations`` and ``experience_message_get`` are retired
# (``composition.catalog``).
TRACE_READS = frozenset({"trace_overview", "trace_read", "trace_open", "trace_search", "instruction_at"})
EXPERIENCE_WORK = TRACE_READS | frozenset({"experience_run_finish", "experience_tool_problems", "experience_tool_patterns",
                                           "experience_observations_submit", "experience_classes_list", "experience_class_add",
                                           "agentic_delta_proposal_submit", "agentic_delta_proposal_revise"})
EXPERIENCE_READS = frozenset({"experience_run_get", "experience_run_request", "experience_clusters_list",
                              "experience_cluster_get", "agentic_delta_proposals_list", "agentic_delta_proposal_get"})
EXPERIENCE_WORK = EXPERIENCE_WORK | frozenset({"flare_close"})
EXPERIENCE_READS = EXPERIENCE_READS | frozenset({"flares_list", "flare_get", "preferences_list"})
# The Watcher, the read-only hourly agent (``qorqut.watcher``, docs/WATCHER.md §2): its own operations and nobody
# else's, and the one read it must not have even though Ordubashy may, because it would put a question to the owner.
WATCHER_WORK = frozenset({"watcher_run_get", "watcher_window_read", "watcher_promises_list", "watcher_stalled_list",
                          "watcher_ask_check", "watcher_report_send"})
WATCHER_OWNER_CONTACT = frozenset({"request_user_input"})
# Reads the Watcher would get by Ordubashy's route while their handlers refuse it for its role whatever the arguments: it
# does not see them, and its access stays as it is.
WATCHER_HANDLER_REFUSED = frozenset({
    # The owner or the configured Ordubashy only.
    "conversation_history_get", "conversation_history_search", "documents_health", "preferences_list", "records_health", "work_review_get",
    "project_record_get", "project_items_list", "project_items_candidates", "project_item_get",
    "tasks_move_targets", "tasks_move_to_project_preview", "tables_move_to_project_preview",
    "notes_move_to_project_preview", "owner_conversation_get", "tasks_records_list",
    # The configured Ordubashy only.
    "settings_get", "tasks_overview", "journal_entries_list", "journal_entry_get",
    # The Todo board of Ordubashy.
    "attention_get", "todo_get",
    # The owner, Ordubashy and the Learning Applier only.
    "extensions_list", "experience_run_get", "experience_clusters_list", "experience_cluster_get",
    "agentic_delta_proposals_list", "agentic_delta_proposal_get", "flares_list", "flare_get",
    # Workflow runs: the owner, Ordubashy and the agents that can be given a run.
    "workflow_run_get", "workflow_runs_list",
    # The Learning Applier only.
    "overseer_application_get", "overseer_application_recovery_status", "overseer_delta_get", "overseer_deltas_list",
    "overseer_due_get", "overseer_due_list", "overseer_episode_get", "overseer_evidence_list",
    "overseer_outside_delta_get", "overseer_outside_deltas_list", "overseer_owner_request_get",
    "overseer_owner_requests_list", "overseer_proposals_list",
})
# Every worker always has the note tools in the projects it works in: the worker roles grant these
# five operations in their role files, and an agent-profile override may neither deny one nor hold it for signoff. Only
# the worker roles are protected: the coordinator keeps its own owner lever (an override may still narrow it), and the
# Watcher is read-only by its own rule set, which decides every operation for that role before this one.
WORKER_NOTE_OPERATIONS = frozenset({"notes_get", "notes_list", "notes_create", "notes_update", "notes_register"})
WORKER_NOTE_ROLES = WORKER_ROLES | {SESSION_ROLE}
# Workflow runs (``qorqut.workflow_runs``): the owner and Ordubashy ask for runs and keep schedules, the agent that was given
# a run reads, works and finishes it.
WORKFLOW_RUN_REQUESTS = frozenset({"workflow_run_request", "workflow_runs_list", "workflow_run_cancel"})
WORKFLOW_RUN_READS = frozenset({"workflow_run_get"})
WORKFLOW_RUN_FINISH = frozenset({"workflow_run_finish"})
# Working a run's steps: the agent that was given it marks steps done and supplies arguments (so may Ordubashy, who then acts
# as the lead); only Ordubashy confirms or skips a step. The owner reaches all four through the dashboard.
WORKFLOW_RUN_STEPS = frozenset({"workflow_step_done", "workflow_run_supply"})
WORKFLOW_RUN_DECISIONS = frozenset({"workflow_step_confirm", "workflow_step_skip"})
# Unified schedules (``qorqut.schedules``): Ordubashy creates/edits session and script schedules via owner Signoff;
# message schedules, pause/resume/remove (a to-read card for a session or script), run-now and reads are direct for Ordubashy
# (handlers enforce per-kind authority).
SCHEDULES_SIGNOFF = frozenset({"schedules_session_set", "schedules_script_set"})
# Reminders are message schedules: create, edit, cancel and pause are Ordubashy's (and the owner's) alone, with no card; snooze and
# dismiss also belong to the recipient (the handler checks who the recipient is). Sessions, the Learning Applier and the Watcher
# have neither.
SCHEDULES_RECIPIENT = frozenset({"schedules_message_snooze", "schedules_message_dismiss"})
SCHEDULES_DIRECT = frozenset({
    "schedules_message_set", "schedules_pause", "schedules_remove", "schedules_run_now", "schedules_tasks_set",
    "schedules_list", "schedules_get", "schedules_history", *SCHEDULES_RECIPIENT,
    # Script schedules (routines): stop and costs are direct; a Global script also needs manage_global_routines (the handler checks).
    "schedules_script_stop", "schedules_script_costs", "schedules_preview",
})
SCHEDULES_OPERATIONS = SCHEDULES_SIGNOFF | SCHEDULES_DIRECT
# The Watcher reads reminder schedules only (shape reminder; its BRIEF checks that a promise is held); the handler refuses the rest.
WATCHER_SCHEDULE_READS = frozenset({"schedules_list", "schedules_get"})


# What reaches other people in the owner's name is proposed by the coordinator alone (``qorqut.extensions.owner_sends_decision``).
# The mail extensions apply it in their own sending rules; WhatsApp and Slack were his already; the calendar invitation,
# a host tool, is decided here, before any override.
CORE_OWNER_SENDS = frozenset({"calendar_event_invite"})


def _owner_sends(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in CORE_OWNER_SENDS:
        return owner_sends_decision(role_id)


def _extension_policy(name, defaults, overrides, registry, **scope):
    rule = getattr(registry, "extension_policy_rules", {}).get(name)
    return rule(name, defaults, overrides, registry, **scope) if rule else None


def _prerequisites(name, defaults, overrides, registry, *, role_id, scope, resolve):
    base = CRM_PREREQUISITES.get(name)
    if base is None:
        return None
    # Re-enter with the caller's own scope: the helper defaults to project, which would judge a Global call by the
    # project rule. The prerequisite keeps its Global capability, role and explicit-grant rules; nothing carries over.
    required = resolve(base, scope=scope)
    if name in overrides:
        own = PolicyDecision(overrides[name], "agent_override")
    elif name in defaults:
        own = PolicyDecision(defaults[name], "role_default")
    else:
        own = required
    decision = required if STRENGTH[required.mode] > STRENGTH[own.mode] else own
    if decision.mode == "signoff" and not registry.metadata(name).supports_signoff:
        # A requirement inherited from the prerequisite that this operation cannot stage as a Signoff is a refusal.
        return PolicyDecision("deny", "prerequisite_signoff_unsupported")
    return decision


def _user_input(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # Eligible roles are necessary, never sufficient: the handler checks the exact active identity.
    # A role default or explicit grant remains required, and an explicit deny wins.
    if name == "request_user_input" and role_id not in (ORDUBASHY_ROLE, LEARNING_APPLIER_ROLE):
        return PolicyDecision("deny", "user_input_ordubashy_only")


def _ordubashy_reads(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # Among agents the conversation with the owner is Ordubashy's alone: no role file and no override gives it to
    # another role. Ordubashy's own decision follows below, so an explicit deny on it is still respected. A worker may call
    # the read by ID, which its handler limits to the owner's messages in that worker's own chat.
    if name in ORDUBASHY_READS and role_id != ORDUBASHY_ROLE and not (name in WORKER_OWN_READS and role_id in WORKER_ROLES):
        return PolicyDecision("deny", "conversation_history_ordubashy_only")
    if name in ORDUBASHY_SETTINGS and role_id != ORDUBASHY_ROLE:
        return PolicyDecision("deny", "owner_settings_ordubashy_only")
    if name in EXTENSION_CHANGES and role_id != ORDUBASHY_ROLE:
        return PolicyDecision("deny", "extension_changes_ordubashy_only")
    if name in EXTENSION_READS and role_id not in (ORDUBASHY_ROLE, LEARNING_APPLIER_ROLE):
        return PolicyDecision("deny", "extension_list_ordubashy_and_applier_only")


# The retired filing tool stays available to every agent so it can explain its replacement.
EXPERIENCE_FILING = frozenset({"experience_observation_file"})
# Historical rule checks stay host-only and held for the owner.
EXPERIENCE_RULE_CHECK = "experience_rule_check"
# Ordubashy's asks to install, update or remove a downloaded extension (``qorqut.domains.extension_tools``).
EXTENSION_DOWNLOADS = frozenset({"extensions_install", "extensions_remove"})
# ``preference_set`` under its old name: its descriptor stays for the Signoffs made with it and refuses every call.
RETIRED_PREFERENCE_SET = "skill_rule_set"
# Operations the host itself stages as an agent's proposal, and retired ones kept for their history: offered to no agent as a
# tool and refused over MCP.
HOST_STAGED_OPERATIONS = frozenset({EXPERIENCE_RULE_CHECK, spend_approval.OPERATION, RETIRED_PREFERENCE_SET})


def _experience(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # The Learning Applier's two workflows. What reads and files in a run is that role's alone, and what shows the
    # clusters, the delta proposals and the runs is also the coordinator's. The Trace reads are the one part the Watcher
    # reads too (docs/WATCHER.md §2). No role file names these tools and none can give them to another role; an explicit
    # deny in a role file or an override is still respected. Each handler proves the exact identity again.
    if name == "flare_raise":
        if "deny" in (overrides.get(name), defaults.get(name)):
            return PolicyDecision("deny", "experience_filing_denied")
        return PolicyDecision("allow", "experience_filing")
    if name in EXPERIENCE_FILING:
        # Every role may call the retired tool; an explicit deny is still respected.
        if "deny" in (overrides.get(name), defaults.get(name)):
            return PolicyDecision("deny", "experience_filing_denied")
        return PolicyDecision("allow", "experience_filing")
    if name == EXPERIENCE_RULE_CHECK:
        return PolicyDecision("signoff", "experience_rule_check_owner")
    roles = ((LEARNING_APPLIER_ROLE, WATCHER_ROLE) if name in TRACE_READS else
             (LEARNING_APPLIER_ROLE,) if name in EXPERIENCE_WORK else
             (LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE) if name in EXPERIENCE_READS else None)
    if roles is None:
        return None
    if role_id not in roles or "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", "experience_workflow_role")
    return PolicyDecision("allow", "experience_workflow")


def _workflow_runs(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # No role file names these tools and none can give them to another role; an explicit deny in a role file or an override
    # is still respected. Each handler proves the exact identity again, and a run is read and finished by its own agent only
    # Ordubashy is allowed every tool a session or the Learning Applier is, because none he creates may hold a tool beyond his own
    # mode; the handler of ``workflow_run_finish`` still refuses him, since the run is not his.
    roles = (ORDUBASHY_ROLE,) if name in WORKFLOW_RUN_REQUESTS | WORKFLOW_RUN_DECISIONS else (
        (ORDUBASHY_ROLE, SESSION_ROLE, LEARNING_APPLIER_ROLE)
        if name in WORKFLOW_RUN_READS | WORKFLOW_RUN_STEPS | WORKFLOW_RUN_FINISH else None)
    if roles is None:
        return None
    if role_id not in roles or "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", "workflow_run_role")
    return PolicyDecision("allow", "workflow_run")


def _schedules(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Unified schedules rule for Ordubashy: session and script create/edit always require Signoff (overrides may deny
    but never loosen); message schedules, pause/remove, run-now and reads are allowed unless explicitly denied. Other
    roles receive no grant from this rule."""
    if name in SCHEDULES_RECIPIENT:
        if role_id is None or role_id in (SESSION_ROLE, LEARNING_APPLIER_ROLE, WATCHER_ROLE) or "deny" in (
                overrides.get(name), defaults.get(name)):
            return PolicyDecision("deny", "schedules_role_denied")
        return PolicyDecision("allow", "schedules_recipient")
    if name in {"schedules_message_set", "schedules_run_now"} and role_id != ORDUBASHY_ROLE:
        return PolicyDecision("deny", "schedules_role_denied")
    if name not in SCHEDULES_OPERATIONS or role_id != ORDUBASHY_ROLE:
        return None
    if "deny" in (overrides.get(name), defaults.get(name)):
        return PolicyDecision("deny", "schedules_role_denied")
    if name in SCHEDULES_SIGNOFF:
        return PolicyDecision("signoff", "schedules_owner_approval")
    return PolicyDecision("allow", "schedules_ordubashy")


def _owner_approvals(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in {"agent_browser_manage", "website_sign_in"}:
        # Standing owner authority for the configured Ordubashy over the browser the agents use: no per-action Signoff and no role
        # file or override can widen it to another role. The handler still proves the exact configured Ordubashy; an
        # explicit deny override remains respected.
        if role_id != ORDUBASHY_ROLE or overrides.get(name) == "deny":
            return PolicyDecision("deny", "browser_management_role")
        return PolicyDecision("allow", "browser_management_owner_authority")
    if name in EXTENSION_DOWNLOADS:
        # Installing, updating or removing a downloaded extension is the owner's decision: always held for his approval,
        # whatever an override says, and Ordubashy's alone to ask for. An explicit deny override is still respected.
        # Global is not judged here: the tools' only scope is Global, and their handler admits Ordubashy only there. The
        # tool listing judges a tool in the project scope, so a scope condition here would hide them from him.
        if role_id != ORDUBASHY_ROLE or overrides.get(name) == "deny":
            return PolicyDecision("deny", "extension_changes_ordubashy_only")
        return PolicyDecision("signoff", "extension_changes_owner_approval")
    if name == "owner_action_propose":
        # This is delegation of an exact change, never an owner identity/grant.
        # Even an 'allow' override must not remove the human approval boundary.
        granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
        return PolicyDecision("signoff" if role_id == "ordubashy" and granted else "deny",
                              "ordubashy_owner_approval")


def _learning_applier(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "learnings_decide" and role_id != "learning-applier":
        return PolicyDecision("deny", "learning_applier_only")


def _worker_note_tools(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """The owner's standing grant of the note tools to every worker, decided before the agent's own override: a role that
    grants one of the five operations keeps it ``allow`` whatever a profile override says, so one saved before this rule
    (or set through a path that does not validate it) no longer takes the tool away. An ``allow`` override is the grant
    itself and is untouched; a role that stops granting an operation is no longer protected here, and the ordinary
    precedence decides it again."""
    if (name in WORKER_NOTE_OPERATIONS and role_id in WORKER_NOTE_ROLES
            and overrides.get(name) in ("deny", "signoff") and defaults.get(name) == "allow"):
        return PolicyDecision("allow", "worker_note_tools")


def _context_questions(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # The rule is Context's; the host supplies the Learning Applier role.
    return question_rule(name, defaults, overrides, registry, role_id=role_id, scope=scope, resolve=resolve,
                         learning_applier_role=LEARNING_APPLIER_ROLE)


def _personal_record(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # The rule is Context's; the host supplies the coordinator role.
    return personal_rule(name, defaults, overrides, registry, role_id=role_id, scope=scope, resolve=resolve,
                         coordinator_role=ORDUBASHY_ROLE)


def _standing_defaults(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == "signoffs_input_answer_delegated":
        return PolicyDecision("allow" if role_id == "ordubashy" else "deny", "management_delegated_input")
    if name in INBOX_OPERATIONS:
        return PolicyDecision("allow", "core_default")
    if name in PROJECT_OPERATIONS:
        # An explicit deny override was already honored above; the handler's identity and Project-reach gates still run.
        return PolicyDecision("allow", "core_default")
    shared_read = shared_read_decision(name)
    if shared_read is not None:
        return shared_read
    if name in {"owner_conversation_get", "owner_conversation_send"} and scope == "project" and name not in defaults:
        # The owner's reach of the active project and source reads are checked again by the conversation service.
        return PolicyDecision("allow", "project_owner_channel")


def _declared_default(registry, name):
    try:
        return registry.get(name).default_mode
    except DomainError:
        return None


def _fallback_defaults(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name in {'signoffs_source_link', 'signoffs_source_unlink'}:
        # Existing role installations inherit only their input-request authority; the handler checks both endpoints.
        return resolve('signoffs_input_create')
    declared = _declared_default(registry, name)
    if declared is not None:
        # A selected provider package declared this standing mode on its own operation; the mode only applies once
        # the operation's other gates (plugin grant, global capability, scope) establish access.
        return PolicyDecision(declared, "core_default")
    if name in WORKSPACE_OPERATIONS:
        # Presentation state only; the workspace registry still gates each type.
        from qorqut.workspaces import WORKSPACE_ROLES
        return PolicyDecision("allow" if role_id in WORKSPACE_ROLES else "deny", "workspace_role")
    if name in READS_AS_TASK or name == "tasks_follow":
        # Reading a Task's thread, listing its notes and following it are all decided by the Task read grant.
        return resolve("tasks_get")
    if name in {"actions_follow", "actions_thread_get"}:
        # Following an Action and reading its discussion are decided by the Action read grant, as for Tasks.
        return resolve("actions_get")
    if name == "tags_list":
        # Listing the shared tag catalog follows the Task read grant; a tag never grants access to anything.
        return resolve("tasks_get")
    if name == "agents_icons_list":
        # Static metadata for choosing a worker icon; whoever may list agents may list the icons, with no role republish.
        return resolve("agents_list")
    if name in CORE_DEFAULT_ALLOWED:
        return PolicyDecision("allow", "core_default")


# Owner parity for the coordinator. The owner works through Ordubashy, so an agent tool that nothing above decided is
# allowed to that role instead of denied: a tool added later reaches the coordinator without a role republish, and a
# forgotten role entry can no longer lock it out of operational work. What stays the owner's is written down, never
# implied: an owner-only operation (the evaluator refuses it before any rule), an explicit deny in the role file or an
# override, the approval rules above (a Signoff stays a Signoff), a tool no agent can call (not exposed on MCP), and the
# names below. The plugin grant, the global capability and each handler's own identity check still apply.
ORDUBASHY_WITHHELD = frozenset({
    # The Learning Applier's own pipeline, and the learnings themselves: what the owner wants done from now on reaches the
    # coordinator as preferences.
    "learnings_legacy_pending", "learnings_review_get", "learnings_review_list",
    "learnings_extract", "learnings_get", "learnings_list",
    # The channel other agents use to reach the coordinator; it cannot write to itself.
    "management_message_send",
    # Orientation of the owner's own code sessions.
    "owner_session_bootstrap",
    # The owner's dashboard progress views; their handlers answer the owner alone.
    "project_progress_get", "global_progress_get",
})


def _ordubashy_parity(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if role_id == ORDUBASHY_ROLE and name not in ORDUBASHY_WITHHELD and "mcp" in registry.metadata(name).exposure:
        return PolicyDecision("allow", "ordubashy_owner_parity")


def _plugin_tool(registry, name):
    """Whether the operation comes from a plugin package: it names a plugin grant that must be held. A catalog name with no
    handler installed (a retired one) is no plugin tool and is left to its own refusal."""
    try:
        return registry.required_plugin_for(name) is not None
    except DomainError:
        return False


def _watcher(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """The Watcher, the read-only hourly agent (docs/WATCHER.md §2): its whole rule set, decided before any role file or
    override is consulted.

    For role ``watcher``: its own operations are allowed; every operation whose catalog effect kind is not ``read`` is
    refused; so is a plugin's tool (a contract extension's tool is refused by the engine's own not-in-effect gate) and a
    read whose handler refuses the Watcher (``WATCHER_HANDLER_REFUSED``); the Trace reads are allowed; and every other
    ``read`` with ``mcp`` exposure that Ordubashy is allowed is allowed by his own
    route (his role-keyed reads and his owner parity), minus what the owner withholds from him and minus the one read that
    would put a question to the owner. Everything else is refused. Every other role is refused the Watcher's own
    operations and left to the rest of the rules."""
    if name in WATCHER_WORK:
        return (PolicyDecision("allow", "watcher_work") if role_id == WATCHER_ROLE
                else PolicyDecision("deny", "watcher_work_role"))
    if role_id != WATCHER_ROLE:
        return None
    if name in WATCHER_OWNER_CONTACT:
        return PolicyDecision("deny", "watcher_no_owner_contact")
    if name in WATCHER_HANDLER_REFUSED:
        return PolicyDecision("deny", "watcher_handler_refused")
    if name in SCHEDULES_OPERATIONS:
        # The Watcher reads reminder schedules and nothing else of them (``ScheduleOperations.watcher_reader`` refuses the rest).
        if name in WATCHER_SCHEDULE_READS:
            return PolicyDecision("allow", "watcher_schedule_read")
        return PolicyDecision("deny", "watcher_schedules_read_only")
    if name == spend_approval.OPERATION:
        # The owner's approval of a paid lookup has one deciding rule, and it is placed before this one.
        return None
    metadata = registry.metadata(name)
    if metadata.effect_kind != "read":
        return PolicyDecision("deny", "watcher_read_only")
    if _plugin_tool(registry, name):
        return PolicyDecision("deny", "watcher_core_only")
    if name in TRACE_READS:
        return PolicyDecision("allow", "watcher_trace_read")
    if "mcp" in metadata.exposure and name not in ORDUBASHY_WITHHELD:
        # Ordubashy's own route, judged with the Watcher's maps: an explicit deny in its role file or profile still
        # narrows, and nothing can widen.
        allowed = evaluate(name, defaults, overrides, registry, rules=HOST_POLICY_RULES, role_id=ORDUBASHY_ROLE, scope=scope)
        if allowed.mode == "allow":
            return PolicyDecision("allow", "watcher_ordubashy_read")
    return PolicyDecision("deny", "watcher_not_allowed")


SESSION_MANAGER_OPERATIONS = frozenset({
    'sessions_start', 'sessions_wait', 'sessions_send', 'sessions_stop', 'sessions_list', 'sessions_get',
    'sessions_model_set', 'sessions_type_save', 'sessions_types_list',
})
SESSION_SIGNOFF_OPERATIONS = frozenset({'sessions_type_save'})
_SESSION_GUARD = threading.local()


SESSION_MESSAGE_REFUSAL = ("A session reports to its manager with session_report (done, question or blocked); "
                           "it cannot send agent messages.")
SESSION_MESSAGE_OPERATIONS = frozenset({"agents_message_send", "agents_messages_list", "agents_message_recipients"})


def _sessions(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Session management belongs to the coordinator; the session reports only for itself."""
    if name in SESSION_MANAGER_OPERATIONS:
        if role_id != ORDUBASHY_ROLE or 'deny' in (defaults.get(name), overrides.get(name)):
            return PolicyDecision('deny', 'sessions_manager_only')
        return PolicyDecision('signoff' if name in SESSION_SIGNOFF_OPERATIONS else 'allow', 'sessions_manager')
    if name in ('session_report', 'public_act_check'):
        return PolicyDecision('allow' if role_id == SESSION_ROLE else 'deny', 'sessions_report_role')
    if role_id == SESSION_ROLE:
        if name in SESSION_MESSAGE_OPERATIONS:
            return PolicyDecision('deny', 'sessions_restricted', {'refusal': SESSION_MESSAGE_REFUSAL})
        if (name.startswith(('signoffs_', 'focus_', 'telegram_', 'agents_', 'todo_', 'schedules_message_',
                                  'broadcast'))
                or name in {'inbox_subscribe', 'inbox_unsubscribe', 'tasks_complete', 'owner_conversation_send', 'owner_action_propose', 'management_route',
                            'management_message_send', spend_approval.OPERATION}):
            return PolicyDecision('deny', 'sessions_restricted')
        # A session never raises an owner card: what would need a Signoff is denied.
        if not getattr(_SESSION_GUARD, 'inside', False):
            _SESSION_GUARD.inside = True
            try:
                decision = resolve(name, scope)
            finally:
                _SESSION_GUARD.inside = False
            if decision.mode == 'signoff':
                return PolicyDecision('deny', 'sessions_no_signoff')
    return None


def _expert(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if role_id == 'expert':
        # The class's own map holds the mode each tool of its groups carries, from the tool's own declaration.
        # Those are Global tools, and the message is the one fixed write; everything else is denied, whatever a role file
        # or an override says.
        if name != 'agents_message_send' and scope == 'global' and defaults.get(name) in ('allow', 'signoff'):
            return PolicyDecision(defaults[name], 'expert_group_tool')
        return PolicyDecision('allow' if name == 'agents_message_send' and scope == 'global' else 'deny',
                              'expert_message_only')


def _expert_send(name, defaults, overrides, registry, *, role_id, scope, resolve):
    if name == 'expert_message_send':
        return PolicyDecision('signoff' if role_id == ORDUBASHY_ROLE else 'deny', 'expert_message_owner_approval')


def _preference_set(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # A preference is the owner's decision: Ordubashy proposes it, nobody else, and no role file or override can take the
    # Signoff away.
    if name in ('preference_set', RETIRED_PREFERENCE_SET):
        return PolicyDecision('signoff' if role_id == ORDUBASHY_ROLE else 'deny', 'preference_owner_approval')


HOST_POLICY_RULES = PolicyRules(
    # The session restrictions precede approval so a session cannot raise an owner card.
    # The Watcher's rule set comes next, so for its role it decides before every role-keyed rule below (its point 5
    # reuses the coordinator's route, which those rules would otherwise refuse it).
    # ``_preference_set`` comes before ``_expert``, which would take a mode from an Expert class's map.
    # ``_prerequisites`` precedes the blanket Global-table rule so a new Table operation is never decided by it alone.
    # ``_worker_note_tools`` holds the owner's note-tool grant above every worker's own override.
    before_override=(_sessions, spend_approval.policy_rule, _watcher, _preference_set, _expert, _expert_send, _owner_sends, _extension_policy, _user_input, _ordubashy_reads,
                     _experience, _workflow_runs, _schedules, _prerequisites, global_tables, archive_approval_rule,
                     _owner_approvals, _learning_applier, _worker_note_tools, _context_questions, _personal_record),
    after_override=(_standing_defaults,),
    after_default=(_fallback_defaults, _ordubashy_parity),
)


def resolve_operation_policy(operation_name, defaults, overrides, registry, *, role_id=None, scope="project"):
    """The Operations evaluator bound to the host's rules, for effective-configuration inspection."""
    return evaluate(operation_name, defaults, overrides, registry, rules=HOST_POLICY_RULES, role_id=role_id, scope=scope)
