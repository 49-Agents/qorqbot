from contextlib import closing, contextmanager
import importlib

from qorqut_operations.background import BackgroundService
from qorqut_operations.contracts import DomainError, utc_now

from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.composition.assembly import host_assembly, open_database
from qorqut.composition.extension_tables import recorded
from qorqut.native_chat import store as chat
from qorqut.service.changes import ChangeFeed
from qorqut.service.runtime import build_runtime

# Operations whose approved, not started action is left to run, with the reason. Every other one, an unknown one or an
# extension's included, counts as an action outside and is stopped.
INSIDE = {name: reason for reason, names in (
    ("Writes records of actions, the CRM, tags and relationships here",
     "actions_comment actions_correct actions_record actions_withdraw owner_action_propose crm_activity_record "
     "crm_entries_add crm_entries_remove crm_entries_update tags_create relationships_create relationships_remove "
     "relationships_update"),
    ("Writes Tasks, their messages to agents and the timeline here; the agents are off",
     "tasks_assign tasks_comment tasks_complete tasks_config_update tasks_create tasks_update timeline_file"),
    ("Writes tables and their rows here",
     "tables_archive tables_comment tables_create tables_history_retry tables_rows_write tables_update"),
    ("Writes documents, notes and files of this installation",
     "assets_delete assets_update assets_upload data_uploads_upload materials_update notes_create notes_delete "
     "notes_register notes_update notes_upload"),
    ("Changes the Context here or gives it to its own filing",
     "context_document_update context_filing_receipt context_items_archive context_notes_create context_notes_move "
     "context_people_affiliation_set context_people_create context_people_merge context_people_update context_queue_discard "
     "context_queue_retry context_queue_submit context_retract context_retry context_review context_review_reopen "
     "context_topics_create context_topics_move context_upload journal_upload_to_filer"),
    ("Changes agents, their instructions, plugins and permissions here",
     "agents_deactivate agents_update permissions_set plugins_disable plugins_enable plugins_publish preference_set "
     "roles_publish shared_instructions_update skill_rule_set"),
    ("Changes Projects and their Settings here",
     "environment_set project_archive project_config_patch project_config_update project_create"),
    ("Changes or runs routines of this installation; a routine sends nothing to anyone",
     "schedules_script_set"),
    ("Changes session schedules of this installation; agents are off",
     "schedules_session_set"),
    ("Records learnings and rule checks here", "experience_rule_check learnings_extract learnings_record_batch"),
    ("Records the owner's answer on spending; a lookup is made later by an agent", "paid_lookups_spend_approval"),
) for name in names.split()}
# The background jobs that such an action may have queued and that stay as well.
_INSIDE_JOBS = {"tables.version", "tables.global-version", "learnings.extract", "context.file", "context.instruct"}


@contextmanager
def _assembled(paths):
    """Never started."""
    selection = effective_selection(paths.instance_root / "config/extensions.json")
    with closing(open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))) as database:
        # The release's folder is two above its ``app`` component. This loads the extensions' code, which ``settle`` uses.
        runtime = build_runtime(paths.component("app").parent.parent, paths=paths, database=database, extensions=selection)
        with closing(runtime.domains.shared_context):
            yield runtime


def settle(paths, date) -> dict:
    """``date`` is YYYY-MM-DD. A second call changes nothing and returns the same."""
    text = f"Stopped by the restore of {date}. It may already be done. Check, then propose it again."
    with _assembled(paths) as runtime:
        _stop_actions(runtime, DomainError("cancelled", text))
        opener = runtime.native_chat.opener
        opener.stop_all()
        with runtime.database.transaction(operation="safe_start.waiting_messages") as uow:
            for agent_id in chat.waiting_agents(uow.connection):
                chat.undeliver_waiting(uow.connection, agent_id, "restored")
            if "telegram" in runtime.extension_registry.loaded:
                importlib.import_module("qorqut_telegram.store").cancel_waiting(uow, utc_now())
        with runtime.database.read() as uow:
            def count(query, *parameters):
                return uow.connection.execute("SELECT COUNT(*) FROM " + query, parameters).fetchone()[0]

            facts = {
                # By their text, so that a restore that was cut off and runs again counts the earlier ones too.
                "stopped_actions": sum(count(table + " WHERE json_extract(error_json,'$.message')=?", text)
                                       for table in ("signoffs", "jobs")),
                "waiting_approvals": count(
                    "signoffs WHERE state='pending' AND category<>'input_request' AND superseded_by_id IS NULL"),
                "active_schedules": count("schedules WHERE status='active'"),
                "due_reminders": count(
                    "reminders r JOIN schedules s ON s.id=r.id WHERE s.status<>'ended' AND ((s.status='active' AND s.next_at<=?) "
                    "OR EXISTS (SELECT 1 FROM reminder_occurrences o WHERE o.id=r.current_occurrence_id AND o.receipt_json IS NULL "
                    "AND o.close_reason IS NULL))", utc_now())}
            agents = uow.connection.execute(
                "SELECT a.agent_id,p.display_name FROM agent_profiles a JOIN principals p ON p.id=a.agent_id "
                "WHERE a.status='active' AND a.agent_id NOT IN (SELECT agent_id FROM native_session_owners) "
                "ORDER BY p.display_name").fetchall()
        # Only the agents that the dashboard offers: the owner cannot write to another one.
        return {**facts, "agents_without_record": [name for agent_id, name in agents if opener.offered(agent_id)]}


def _stop_actions(runtime, error):
    with runtime.database.read() as uow:
        approved = [identity for identity, operation in uow.connection.execute(
            "SELECT id,operation_name FROM signoffs WHERE state='approved'") if operation not in INSIDE]
        # Applied, with a queued job that has not reached the outside.
        queued = [identity for identity, kind, operation in uow.connection.execute(
            "SELECT j.id,j.kind,s.operation_name FROM signoffs s JOIN jobs j "
            "ON j.id=COALESCE(json_extract(s.apply_result_json,'$.data.job_id'),s.execution_job_id) WHERE s.state='applied' "
            "AND j.state IN ('queued','running') AND json_extract(j.result_json,'$.dispatch_intent') IS NULL")
            if operation not in INSIDE or kind not in _INSIDE_JOBS]
    background = BackgroundService(runtime.application, runtime.programs, runtime.authority, locks=runtime.locks)
    for identity in queued:
        background.end(identity, error)
    for identity in approved:
        runtime.application.signoffs.end_approved(identity, error)
