from qorqut_context.integration import registration as context_registration
from qorqut_operations import crm, tables as operations_tables
from qorqut_operations.history_exports import (ExportCatalog, HistoryContribution, Integer, PRIVATE_EXCLUDED, SEPARATE_HISTORY,
                                               TECHNICAL_EXCLUDED, TableClassification, TableExport, Text)
from qorqut_operations.inbox import CLASSIFICATIONS as INBOX_CLASSIFICATIONS, HISTORY_CONTRIBUTION as INBOX_HISTORY
from qorqut_operations.records import exports as record_exports
from qorqut_operations.relationships import exports as relationship_exports

from .projections import action_snapshot, attribution, failed_routine_runs, public_message_attributions, public_signoff_notes


def _table(name, columns, key, **options):
    """Selected ``columns`` in order: ``#`` marks an integer, ``?`` a nullable one, others are non-null text."""
    typed = {}
    for column in columns.split():
        kind = Integer if "#" in column else Text
        typed[column.rstrip("#?")] = kind(nullable=True) if "?" in column else kind()
    return TableExport(name, typed, tuple(key.split()), **options)


def _classify(tables, reason, disposition=PRIVATE_EXCLUDED, *extra):
    return [TableClassification(table, disposition, reason, *extra) for table in tables.split()]


_AUTHORITY = "Owner input, authority, execution and evidence ledgers contain private source or provider data; excluded from general history."
_CHAT = "Native conversations, archived inputs and saved read state are protected separately; no Chat bytes in general history."
_DIRECT = "Private direct conversations and their delivery/projection metadata remain excluded."
_IDENTITY = "Authentication, credentials, private integration bindings and exact identity/control material."
_EFFECTS = "Exact prepared effects, raw job payloads and external-effect evidence stay in protected recovery storage."
_LEARNING = "Raw evidence, application payloads and learning work packages can contain private source data."
_TRACES = "Diagnostics and execution traces can embed private source or provider data."
_ATTENTION = "Private Attention state and operational history are excluded from general history."
_EXPERIENCE = ("Observations about the owner's conversations and agent tool calls, the proposals drawn from them and the workflow "
               "queue quote private owner messages; excluded from general history.")
_MACHINERY = "Transient mutation, claim, scheduling and observer machinery; authoritative record state is exported separately."
_RUNTIME = "Installation and service runtime bookkeeping is not an authored operational record."


def catalog(extensions=()):
    """The host's fixed export contract, then the selected extensions' contributions; a new table stays unclassified until named."""
    inbox = {row.table: row for row in INBOX_CLASSIFICATIONS}
    exports = {
        "host.identity": [
            _table("principals", "id kind display_name active# revision# created_at updated_at", "id"),
            _table("projects", "id slug name revision# created_at updated_at archived_at? archived_by? parent_id? archived_with?",
                   "id"),
            _table("agent_profiles", "agent_id principal_id name status revision# created_at updated_at", "agent_id"),
        ],
        "host.tasks": [
            _table("tasks", "project_id? id title status due? archived# created_by revision# created_at updated_at snoozed_until? "
                            "snooze_generation# kind parent_id?", "project_id id"),
            _table("task_completions", "project_id task_id completed_at?", "project_id task_id"),
            # Ids and scopes of Task moves between projects; no Task content.
            _table("task_moves", "seq# move_id task_id source_project_id? destination_project_id task_created_at "
                                 "previous_parent_id? revision_before# revision_after# actor_id moved_at", "seq"),
        ],
        "host.actions": [
            _table("action_logs", "project_id? id category? action_text performed_by? recorded_by origin occurred_at "
                                  "occurred_date? occurred_hour#? time_precision time_zone withdrawn# revision# created_at "
                                  "updated_at", "project_id id"),
            _table("action_revisions", "project_id? action_id revision# operation recorded_by performed_by? created_at",
                   "action_id revision", structured={"snapshot_json": action_snapshot()}),
            _table("action_projects", "action_id project_id created_at", "action_id project_id"),
        ],
        "host.tags": [
            _table("tags", "id label_key label created_by created_at", "id"),
            _table("item_tags", "project_id? item_type item_id tag_id applied_by applied_at",
                   "project_id item_type item_id tag_id"),
        ],
        "host.project_links": [
            _table("project_item_links", "project_id id target_type target_id target_project_id? target_namespace revision# "
                                         "created_by created_at updated_at", "project_id id"),
        ],
        "host.relationships": [*relationship_exports.EDGE_EXPORTS, *record_exports.EXPORTS,
                               *relationship_exports.REVIEW_EXPORTS],
        "host.discussion": [
            _table("thread_messages", "project_id? id item_type item_id kind body summary? author_id? recorder_id event_id#? "
                                      "created_at reference_namespace?", "project_id id",
                   structured={"attribution_json": attribution()}),
            _table("thread_follows", "project_id? item_type item_id principal_id following# explicit# reason created_at updated_at",
                   "project_id item_type item_id principal_id"),
        ],
    }
    later = {
        "host.signoffs": [
            _table("message_attributions", "message_type message_id author_id recorder_id", "message_type message_id",
                   structured={"attribution_json": attribution()}, selector=public_message_attributions),
            _table("signoffs", "id review_project_id? review_scope_kind proposer_principal_id proposer_agent_id? "
                               "initiated_by_principal_id? operation_name operation_version# proposal_revision# state "
                               "status_revision# updated_sequence# applied_at? supersedes_id? superseded_by_id? created_at "
                               "updated_at category execution_job_id?", "id"),
            # Task identities only, no report or card text.
            _table("signoff_report_tasks", "signoff_id task_id task_project_id? revision# created_by created_at", "signoff_id"),
            _table("signoff_about_tasks", "id signoff_id task_id revision# created_by created_at", "id"),
            _table("signoff_notes", "sequence# id signoff_id body created_by created_at summary?", "sequence",
                   selector=public_signoff_notes),
        ],
        # Quoted words and links are opaque JSON and stay out.
        "host.timeline": [
            _table("timeline_entries", "id item_type item_id project_id? sequence# action kind text removes_id? question_id? "
                                       "created_by created_at", "id"),
            _table("timeline_questions", "id item_type item_id project_id? text blocking# raised_by state answer_entry_id? "
                                         "sequence# revision# created_by created_at closed_at?", "id"),
        ],
        "host.routines": [
            _table("routines", "namespace project_id? id name scope target job_kind timeout_seconds# created_at", "namespace id"),
            _table("routine_runs", "id namespace routine_id project_id? trigger slot? state started_at finished_at? revision# "
                                   "created_at updated_at", "id", selector=failed_routine_runs),
        ],
        "host.documents": [
            _table("documents", "id project_id? namespace owning_agent_id? kind path content_hash? availability revision# "
                                "created_at updated_at archived#", "id"),
            *operations_tables.EXPORTS,
        ],
    }
    learning = [
        _table("learning_candidates", "project_id? id work_state? agent_note revision# created_at updated_at scope_key?",
               "project_id id"),
        _table("learning_decisions", "project_id? candidate_id state feedback? decided_by revision# created_at updated_at "
                                     "scope_key?", "project_id candidate_id"),
        _table("learning_history", "project_id? id candidate_id event actor_id created_at scope_key?", "project_id id"),
    ]
    private = [
        *_classify("signoff_submissions signoff_submission_state owner_authority_rollout owner_authority_scopes "
                   "owner_authority_grants owner_authority_effects task_outcomes task_outcome_evidence "
                   "signoff_submission_tasks intake_ledger", _AUTHORITY),
        *_classify("global_chat_actions global_chat_bindings global_chat_events global_chat_messages global_chat_reads "
                   "global_chat_runner global_chat_turns native_agent_counters native_captures native_input_events native_inputs "
                   "native_held_inputs native_owner_turns native_reads native_replies native_session_owners native_sessions",
                   _CHAT),
        inbox["agent_messages"],
        *_classify("owner_conversation_messages owner_conversation_reads owner_conversations", _DIRECT),
        inbox["broadcasts"],
        inbox["broadcast_deliveries"],
        *_classify("focus_cards focus_notes agent_focus workspace_presentations", _DIRECT),
        *_classify("credentials session_registrations session_deliveries machine_registrations project_configs installation "
                   "management_routing", _IDENTITY),
        *_classify("apply_receipts idempotency_receipts jobs", _EFFECTS),
        *context_registration.PRIVATE_CLASSIFICATIONS,
        *_classify("learning_runs working_memory_provenance working_memory_versions journal_reconciliations journal_reviews",
                   _LEARNING),
        *_classify("agent_activity", _TRACES),
        *_classify("agent_attention attention_memberships attention_membership_events attention_workflows attention_reminders",
                   _ATTENTION),
        *_classify("reminders", "Reminder text, recipients and linked items are private and are excluded from general history."),
        *_classify("reminder_occurrences", "Reminder delivery history is private operational state and is excluded from general history."),
        *_classify("browser_cleanup_enrollments",
                   "Default reminder enrollment links private agents and reminders; it is excluded from general history."),
        *_classify("extension_deliveries", "Delivery record: which text of which extension reached which agent conversation, and "
                                           "when; agent bookkeeping, excluded from general history."),
        *_classify("calendar_event_tasks", "Calendar event to Task links are private calendar metadata."),
        *_classify("outbound_attempts", "Outbound attempt records are private bookkeeping of calls to the owner's providers."),
        *_classify("inbox_conversation_deliveries", "Inbox conversation delivery bookkeeping; no content."),
        *_classify("timeline_deliveries", "Delivery bookkeeping: which revision of a timeline each agent conversation was last "
                                          "told; no content."),
        *_classify("compactions", "The log of each agent conversation handoff: what the agent filed about private owner messages; "
                                  "excluded from general history."),
        *_classify("owner_directives", "Private references to owner conversations."),
        *_classify("instruction_receipts", "Private decisions and application evidence."),
        *_classify("experience_runs experience_clusters experience_observations", _EXPERIENCE),
        *_classify("experience_classes", "The kinds of problem an observation can be, with the Learning Applier's own "
                                         "definitions; they belong with the observations about the owner's conversations and "
                                         "agent tool calls, which are excluded from general history."),
        *_classify("agentic_delta_proposals agentic_delta_proposal_links", _EXPERIENCE),
        *_classify("workflow_runs", "A run of a saved workflow by an agent carries its arguments, its result and the owner's or "
                                    "Ordubashy's request; excluded from general history."),
        *_classify("schedules", "A schedule carries its timing, arguments or text; excluded from general history."),
        *_classify("sessions", "A session carries its brief arguments, toolkits and folder; excluded from general history."),
        *_classify("session_updates", "An update carries a session's report text to its manager; excluded from general history."),
        *_classify("session_public_acts", "The public act a session was given quotes the approved text; excluded from general history."),
        *_classify("schedule_firings", "A schedule firing log carries claim outcomes and references; excluded from general history."),
        *_classify("watcher_runs", "The Watcher's hourly queue and the summary of its report are operational state about the "
                                   "owner's private conversations; excluded from general history."),
        *_classify("watcher_items", "The items of the Watcher's reports quote the owner's messages and the records as they stand; "
                                    "excluded from general history."),
        *_classify("agent_checkpoint_findings browser_handles browser_turn_actions browser_turns", _TRACES),
    ]
    technical = [
        *_classify("agentic_inbox_cursor", "Receiver transport cursor and module binding; not an authored operational record.",
                   TECHNICAL_EXCLUDED),
        *_classify("extensions", "Which installed extensions are set up and which agents each is switched on for; installation "
                                 "state, not an authored operational record.", TECHNICAL_EXCLUDED),
        *_classify("change_sequences", _MACHINERY, TECHNICAL_EXCLUDED),
        *context_registration.TECHNICAL_CLASSIFICATIONS,
        inbox["inbox_changes"],
        *_classify("resource_claims routine_slots signoff_attention signoff_notification_schedule signoff_notifications "
                   "task_snooze_wakes inbox_nudge_attempts inbox_nudge_evidence inbox_nudge_needs", _MACHINERY,
                   TECHNICAL_EXCLUDED),
        *_classify("backup_runs maintenance_state intake_start target_identity", _RUNTIME, TECHNICAL_EXCLUDED),
        *_classify("public_ids", "The public name of each record, derived from the record it names; not an authored operational "
                                 "record.", TECHNICAL_EXCLUDED),
        *_classify("artifacts imports learning_scan_state", _RUNTIME, TECHNICAL_EXCLUDED),
    ]
    separate = [
        *operations_tables.CLASSIFICATIONS,
        *crm.CLASSIFICATIONS,
        *_classify("qdv_project_events qdv_document_versions", "Exact authored document revisions and project events have their "
                   "own history.", SEPARATE_HISTORY, "qorqut-docs-versioning"),
        *context_registration.SEPARATE_HISTORY_CLASSIFICATIONS,
    ]

    def exported(groups):
        return [HistoryContribution(owner, exports=tuple(tables)) for owner, tables in groups.items()]

    classified = {"host.private_excluded": private, "host.technical_excluded": technical, "host.separate_history": separate}
    return ExportCatalog((
        *exported(exports),
        INBOX_HISTORY,
        *exported(later),
        context_registration.FILING_HISTORY,
        *exported({"host.learning": learning}),
        *(HistoryContribution(owner, classifications=tuple(rows)) for owner, rows in classified.items()),
        *extensions,
    ))
