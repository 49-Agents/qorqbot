"""The entries of a CRM Table, each of which points at a Task, and the observations recorded about a Task. An entry is removed softly and
an observation never changes. A NULL ``project_id`` is Global, for which SQLite enforces no composite key: guards do. The statements
come after those of discussions, Tasks and Tables."""

from __future__ import annotations

from qorqut_operations.history_exports import PRIVATE_EXCLUDED, SEPARATE_HISTORY, TableClassification
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec, capture_triggers


def _abort(name, event, table, condition, message):
    return f"""CREATE TRIGGER {name} BEFORE {event} ON {table}
WHEN {condition}
BEGIN SELECT RAISE(ABORT,'{message}'); END"""


def _kept(name, table, message):
    return f"""CREATE TRIGGER {name} BEFORE DELETE ON {table}
BEGIN SELECT RAISE(ABORT,'{message}'); END"""


_CONFIGURED_STAGE = """ NOT EXISTS (
    SELECT 1 FROM data_tables t, json_each(t.crm_config_json,'$.stages') s
    WHERE t.project_id IS NEW.project_id AND t.id=NEW.table_id AND json_extract(s.value,'$.id')=NEW.stage_id)"""
_STAGE = "A membership stage must be configured on its CRM"
_TABLE_ITEM = "NEW.item_type='table' AND NOT EXISTS (SELECT 1 FROM data_tables WHERE project_id IS NEW.project_id AND id=NEW.item_id)"

SCHEMA = (
    """CREATE TABLE crm_entries (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    table_id TEXT NOT NULL,
    record_task_id TEXT NOT NULL,
    record_project_id TEXT REFERENCES projects(id),
    record_namespace TEXT NOT NULL CHECK((record_project_id IS NULL AND record_namespace='global')
        OR (record_project_id IS NOT NULL AND record_namespace='project:' || record_project_id)),
    position INTEGER NOT NULL CHECK(position>=0),
    stage_id TEXT,
    cells_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(cells_json)),
    removed INTEGER NOT NULL DEFAULT 0 CHECK(removed IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL REFERENCES principals(id),
    updated_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id,id),
    FOREIGN KEY(project_id,table_id) REFERENCES data_tables(project_id,id),
    FOREIGN KEY(record_project_id,record_task_id) REFERENCES tasks(project_id,id)
)""",
    "CREATE UNIQUE INDEX crm_entries_id_unique ON crm_entries(id)",
    """CREATE UNIQUE INDEX crm_entries_record ON crm_entries(project_id,table_id,record_namespace,record_task_id)
WHERE project_id IS NOT NULL""",
    "CREATE UNIQUE INDEX crm_entries_global_record ON crm_entries(table_id,record_namespace,record_task_id) WHERE project_id IS NULL",
    "CREATE UNIQUE INDEX crm_entries_position ON crm_entries(project_id,table_id,position) WHERE project_id IS NOT NULL",
    "CREATE UNIQUE INDEX crm_entries_global_position ON crm_entries(table_id,position) WHERE project_id IS NULL",
    "CREATE INDEX crm_entries_by_record ON crm_entries(record_namespace,record_task_id)",
    _abort("crm_entries_parent_insert", "INSERT", "crm_entries",
           "NOT EXISTS (SELECT 1 FROM data_tables WHERE project_id IS NEW.project_id AND id=NEW.table_id AND table_kind='crm')",
           "A membership belongs to a CRM table in the same scope"),
    _abort("crm_entries_record_insert", "INSERT", "crm_entries",
           "NOT EXISTS (SELECT 1 FROM tasks WHERE project_id IS NEW.record_project_id AND id=NEW.record_task_id)",
           "A membership names an existing Task in its own scope"),
    _abort("crm_entries_stage_insert", "INSERT", "crm_entries", "NEW.stage_id IS NOT NULL AND" + _CONFIGURED_STAGE, _STAGE),
    _abort("crm_entries_stage_update", "UPDATE OF stage_id", "crm_entries",
           "NEW.stage_id IS NOT NULL AND NEW.stage_id IS NOT OLD.stage_id AND" + _CONFIGURED_STAGE, _STAGE),
    _abort("crm_entries_identity", "UPDATE", "crm_entries",
           """(NEW.id IS NOT OLD.id OR NEW.project_id IS NOT OLD.project_id OR NEW.table_id IS NOT OLD.table_id
  OR NEW.record_task_id IS NOT OLD.record_task_id OR NEW.record_project_id IS NOT OLD.record_project_id
  OR NEW.record_namespace IS NOT OLD.record_namespace OR NEW.created_by IS NOT OLD.created_by
  OR NEW.created_at IS NOT OLD.created_at)
 AND NOT (NEW.id IS OLD.id AND NEW.project_id IS OLD.project_id AND NEW.table_id IS OLD.table_id
  AND NEW.record_task_id IS OLD.record_task_id AND NEW.created_by IS OLD.created_by AND NEW.created_at IS OLD.created_at
  AND NEW.record_project_id IS NOT OLD.record_project_id
  AND relocation_permits(OLD.record_project_id,NEW.record_project_id,OLD.record_task_id))
 AND NOT (NEW.id IS OLD.id AND NEW.project_id IS NOT OLD.project_id AND NEW.table_id IS OLD.table_id
  AND NEW.record_task_id IS OLD.record_task_id AND NEW.record_project_id IS OLD.record_project_id
  AND NEW.record_namespace IS OLD.record_namespace AND NEW.created_by IS OLD.created_by AND NEW.created_at IS OLD.created_at
  AND relocation_permits(OLD.project_id,NEW.project_id,'table:' || OLD.table_id))""",
           "A membership keeps its table, Task and creator; remove it and add the Task again to replace it"),
    _kept("crm_entries_keep", "crm_entries", "A membership is retained; remove it softly"),
    _abort("data_tables_crm_stage_guard", "UPDATE OF crm_config_json", "data_tables", """OLD.table_kind='crm' AND EXISTS (
    SELECT 1 FROM crm_entries e WHERE e.project_id IS OLD.project_id AND e.table_id=OLD.id AND e.stage_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM json_each(NEW.crm_config_json,'$.stages') s WHERE json_extract(s.value,'$.id')=e.stage_id))""",
           "A referenced CRM stage cannot be removed"),
    _abort("data_tables_keep_crm", "DELETE", "data_tables", """EXISTS (SELECT 1 FROM crm_entries WHERE project_id IS OLD.project_id AND table_id=OLD.id)
  OR EXISTS (SELECT 1 FROM thread_messages WHERE project_id IS OLD.project_id AND item_type='table' AND item_id=OLD.id)""",
           "A table with memberships or a discussion is retained"),
    _abort("tasks_keep_crm_entry", "DELETE", "tasks",
           "EXISTS (SELECT 1 FROM crm_entries WHERE record_project_id IS OLD.project_id AND record_task_id=OLD.id)",
           "A Task that belongs to a CRM is retained"),
    _abort("thread_messages_table_scope", "INSERT", "thread_messages", _TABLE_ITEM,
           "A Table discussion belongs to a Table in the same owning scope"),
    _abort("thread_follows_table_scope", "INSERT", "thread_follows", _TABLE_ITEM,
           "A Table follow belongs to a Table in the same owning scope"),
    """CREATE INDEX thread_messages_crm_record ON thread_messages(json_extract(change_json,'$.record.id'),created_at,id)
WHERE item_type='table' AND kind='system'""",
    *capture_triggers("crm_entries", "project_id id table_id record_task_id record_project_id position stage_id cells_json removed "
                      "updated_by revision", ("insert", "update")),
    """CREATE TABLE crm_activity_events (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    event_key TEXT NOT NULL CHECK(length(event_key) BETWEEN 1 AND 300),
    kind TEXT NOT NULL CHECK(kind IN ('email','message','development')),
    summary TEXT NOT NULL CHECK(length(summary) BETWEEN 1 AND 500),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 20000),
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    recorded_by TEXT NOT NULL REFERENCES principals(id),
    source_json TEXT NOT NULL CHECK(json_valid(source_json) AND length(source_json)<=8000),
    corrects_event_id TEXT,
    content_hash TEXT NOT NULL,
    PRIMARY KEY(project_id,id),
    FOREIGN KEY(project_id,task_id) REFERENCES tasks(project_id,id),
    FOREIGN KEY(project_id,corrects_event_id) REFERENCES crm_activity_events(project_id,id)
)""",
    "CREATE UNIQUE INDEX crm_activity_events_global_key ON crm_activity_events(id) WHERE project_id IS NULL",
    """CREATE UNIQUE INDEX crm_activity_events_event_key ON crm_activity_events(project_id,task_id,event_key)
WHERE project_id IS NOT NULL""",
    "CREATE UNIQUE INDEX crm_activity_events_global_event_key ON crm_activity_events(task_id,event_key) WHERE project_id IS NULL",
    "CREATE INDEX crm_activity_events_task ON crm_activity_events(project_id,task_id,occurred_at,id)",
    _abort("crm_activity_events_task_insert", "INSERT", "crm_activity_events",
           "NOT EXISTS (SELECT 1 FROM tasks WHERE project_id IS NEW.project_id AND id=NEW.task_id)",
           "A recorded observation belongs to a Task in the same owning scope"),
    _abort("crm_activity_events_correction_insert", "INSERT", "crm_activity_events", """NEW.corrects_event_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM crm_activity_events WHERE project_id IS NEW.project_id AND id=NEW.corrects_event_id AND task_id=NEW.task_id)""",
           "A correction names an earlier observation of the same Task"),
    _abort("crm_activity_events_immutable_update", "UPDATE", "crm_activity_events",
           """NOT (NEW.project_id IS NOT OLD.project_id AND NEW.id IS OLD.id AND NEW.task_id IS OLD.task_id
  AND NEW.event_key IS OLD.event_key AND NEW.kind IS OLD.kind AND NEW.summary IS OLD.summary AND NEW.body IS OLD.body
  AND NEW.occurred_at IS OLD.occurred_at AND NEW.recorded_at IS OLD.recorded_at AND NEW.recorded_by IS OLD.recorded_by
  AND NEW.source_json IS OLD.source_json AND NEW.corrects_event_id IS OLD.corrects_event_id
  AND NEW.content_hash IS OLD.content_hash AND relocation_permits(OLD.project_id,NEW.project_id,OLD.task_id))""",
           "Recorded observations are immutable; record a correction instead"),
    _kept("crm_activity_events_immutable_delete", "crm_activity_events", "Recorded observations are immutable"),
    _abort("tasks_keep_crm_activity", "DELETE", "tasks",
           "EXISTS (SELECT 1 FROM crm_activity_events WHERE project_id IS OLD.project_id AND task_id=OLD.id)",
           "A Task with recorded observations is retained"),
)

TABLES = {"crm_entries": TableSpec(("project_id", "id"), "project_id"),
          "crm_activity_events": TableSpec(("project_id", "id"), "project_id", False, None)}
IMMUTABLE_FIELDS = {"crm_entries": frozenset({"table_id", "record_task_id", "record_project_id", "record_namespace", "created_by", "created_at"})}
CLASSIFICATIONS = (
    TableClassification("crm_entries", SEPARATE_HISTORY,
                        "Exact per-table snapshots version memberships, local cells and scoped Task references.", "qorqut-tables"),
    TableClassification("crm_activity_events", PRIVATE_EXCLUDED,
                        "Recorded external email/message bodies stay out of broad history exports; database backups retain them."))


def storage_contribution() -> StorageContribution:
    return StorageContribution("crm", TABLES, IMMUTABLE_FIELDS, SCHEMA, required_tables=frozenset(
        {"data_tables", "tasks", "thread_messages", "thread_follows", "inbox_changes"}))
