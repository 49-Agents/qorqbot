"""A safe start after a restore: what a restored installation must not do by itself.

Qorqbot is stopped, the gate is closed and the caller holds the lifetime lock. Only the restored data changes."""
from contextlib import contextmanager
import importlib

from qorqut_operations.background import BackgroundService
from qorqut_operations.contracts import DomainError, utc_now

from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.composition.assembly import host_assembly, open_database
from qorqut.composition.extension_tables import recorded
from qorqut.native_chat import store as chat
from qorqut.service.changes import ChangeFeed
from qorqut.service.runtime import build_runtime

# What stays inside this installation: an approved, not started action of one of these operations is left to run. Everything
# else, every operation of an extension and every unknown one included, counts as outside.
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
     "agents_deactivate agents_update permissions_set plugins_disable plugins_enable plugins_publish "
     "preference_set roles_publish shared_instructions_update skill_rule_set"),
    ("Changes Projects and their Settings here",
     "environment_set project_archive project_config_patch project_config_update project_create"),
    ("Changes or runs routines of this installation; a routine sends nothing to anyone",
     "schedules_script_set"),
    ("Changes session schedules of this installation; agents are off",
     "schedules_session_set"),
    ("Records learnings and rule checks here",
     "experience_rule_check learnings_extract learnings_record_batch"),
    ("Records the owner's answer on spending; a lookup is made later by an agent", "paid_lookups_spend_approval"),
) for name in names.split()}
# The background jobs such an action may queue and keep.
INSIDE_JOBS = {
    "tables.version": "Writes the history of a table here",
    "tables.global-version": "Writes the history of a table here",
    "learnings.extract": "Reads this installation's own records; only the model provider is asked",
    "context.file": "Files into the Context here",
    "context.instruct": "Changes the Context here on an instruction",
}


@contextmanager
def _assembled(paths):
    """The runtime of the restored installation, assembled and never started."""
    selection = effective_selection(paths.instance_root / "config/extensions.json")
    database = open_database(paths, host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
    runtime = None
    try:
        # The workspace is the folder of the release's sources, two above its ``app`` component. The extensions' code is
        # loaded, as at a service start: the Telegram extension's waiting messages are cancelled by its own function.
        runtime = build_runtime(paths.component("app").parent.parent, paths=paths, database=database, extensions=selection)
        yield runtime
    finally:
        try:
            if runtime is not None:
                runtime.domains.shared_context.close()
        finally:
            database.close()


STOPPED = "Stopped by the restore of {}. It may already be done. Check, then propose it again."


def settle(paths, date) -> dict:
    """End the approved outside actions that have not started, turn all agents off, and drop the owner's waiting messages,
    so that nothing old turns one on again. ``date`` is the day of the backup or copy, YYYY-MM-DD. A second call changes
    nothing and returns the same, also the number of stopped actions. Returns what the restore command prints."""
    with _assembled(paths) as runtime:
        text = STOPPED.format(date)
        _stop_actions(runtime, DomainError("cancelled", text))
        opener = runtime.native_chat.opener
        opener.stop_all()
        with runtime.database.transaction(operation="safe_start.waiting_messages") as uow:
            for agent_id in chat.waiting_agents(uow.connection):
                chat.undeliver_waiting(uow.connection, agent_id, "restored")
            if "telegram" in runtime.extension_registry.loaded:
                importlib.import_module("qorqut_telegram.store").cancel_waiting(uow, utc_now())
        with runtime.database.read() as uow:
            facts = _facts(uow.connection, text)
            without = uow.connection.execute(
                "SELECT a.agent_id,p.display_name FROM agent_profiles a JOIN principals p ON p.id=a.agent_id WHERE a.status='active' "
                "AND a.agent_id NOT IN (SELECT agent_id FROM native_session_owners) ORDER BY p.display_name").fetchall()
        # Only the agents the dashboard offers: the owner cannot write to another one.
        return {**facts, "agents_without_record": [row["display_name"] for row in without if opener.offered(row["agent_id"])]}


def _stop_actions(runtime, error):
    with runtime.database.read() as uow:
        # Approved and not applied yet.
        approvals = [row["id"] for row in uow.connection.execute(
            "SELECT id,operation_name FROM signoffs WHERE state='approved'") if row["operation_name"] not in INSIDE]
        # Applied, with a queued job that has not reached the outside.
        jobs = [row["id"] for row in uow.connection.execute(
            "SELECT j.id,j.kind,s.operation_name FROM signoffs s JOIN jobs j "
            "ON j.id=COALESCE(json_extract(s.apply_result_json,'$.data.job_id'),s.execution_job_id) "
            "WHERE s.state='applied' AND j.state IN ('queued','running') "
            "AND json_extract(j.result_json,'$.dispatch_intent') IS NULL")
            if row["operation_name"] not in INSIDE or row["kind"] not in INSIDE_JOBS]
    background = BackgroundService(runtime.application, runtime.programs, runtime.authority, locks=runtime.locks)
    for job_id in jobs:
        background.end(job_id, error)
    for signoff_id in approvals:
        runtime.application.signoffs.end_approved(signoff_id, error)


def _facts(connection, text) -> dict:
    def count(query, *parameters):
        return connection.execute("SELECT COUNT(*) FROM " + query, parameters).fetchone()[0]

    now = utc_now()
    return {
        # Counted by the text, so a restore that was cut off and runs again says the same number.
        "stopped_actions": sum(count(table + " WHERE json_extract(error_json,'$.message')=?", text) for table in ("signoffs", "jobs")),
        "waiting_approvals": count("signoffs WHERE state='pending' AND category<>'input_request' AND superseded_by_id IS NULL"),
        "active_schedules": count("schedules WHERE status='active'"),
        # A reminder whose time has come, or one that is due and was not handed over yet.
        "due_reminders": count(
            "reminders r JOIN schedules s ON s.id=r.id WHERE s.status<>'ended' AND ((s.status='active' AND s.next_at<=?) "
            "OR EXISTS (SELECT 1 FROM reminder_occurrences o "
            "WHERE o.id=r.current_occurrence_id AND o.receipt_json IS NULL AND o.close_reason IS NULL))", now),
    }
