"""Tasks by owning scope, a project or NULL for Global. Assignees and dependencies are ``relationships`` rows, labels are in
``item_tags`` and the discussion is in ``thread_messages``, whose tables have to exist before these."""

from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from . import outcome_schema

STATES = ("open", "working", "blocked", "waiting", "done", "cancelled", "needs_input")
CLOSED_STATES = ("done", "cancelled")
PAUSED_STATES = ("waiting",)
KINDS = ("ordinary", "owner_request")
# They keep a lookup of an id in any letter case from reading every Task.
TASK_ID_NOCASE_INDEX = 'tasks_id_nocase'
TASK_MOVE_ID_NOCASE_INDEX = 'task_moves_task_id_nocase'

SCHEMA = (
    """CREATE TABLE tasks (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','working','blocked','waiting','done','cancelled','needs_input')),
    due TEXT,
    worker_ids_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(worker_ids_json) AND json_type(worker_ids_json)='array'),
    latest_completed_at TEXT,
    fields_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(fields_json)),
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    created_by TEXT NOT NULL REFERENCES principals(id),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    snoozed_until TEXT,
    snooze_generation INTEGER NOT NULL DEFAULT 0 CHECK(snooze_generation >= 0),
    kind TEXT NOT NULL DEFAULT 'ordinary' CHECK(kind IN ('ordinary','owner_request')),
    parent_id TEXT,
    PRIMARY KEY(project_id,id),
    CHECK(parent_id IS NULL OR parent_id <> id)
)""",
    "CREATE UNIQUE INDEX tasks_id_unique ON tasks(id)",
    f"CREATE INDEX {TASK_ID_NOCASE_INDEX} ON tasks(id COLLATE NOCASE)",
    "CREATE INDEX tasks_queue ON tasks(project_id,archived,status,due,id)",
    "CREATE INDEX tasks_working_attention ON tasks(project_id,archived,updated_at DESC,id)",
    "CREATE INDEX tasks_parent ON tasks(project_id,parent_id) WHERE parent_id IS NOT NULL",
    "CREATE INDEX tasks_snoozed ON tasks(snoozed_until) WHERE snoozed_until IS NOT NULL",
    """CREATE TRIGGER tasks_parent_insert BEFORE INSERT ON tasks
WHEN NEW.parent_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tasks p WHERE p.project_id IS NEW.project_id AND p.id=NEW.parent_id)
BEGIN SELECT RAISE(ABORT,'A parent Task belongs to the same owning scope'); END""",
    """CREATE TRIGGER tasks_parent_update BEFORE UPDATE OF parent_id ON tasks
WHEN NEW.parent_id IS NOT NULL AND (
    NOT EXISTS (SELECT 1 FROM tasks p WHERE p.project_id IS NEW.project_id AND p.id=NEW.parent_id)
    OR EXISTS (WITH RECURSIVE up(id) AS (
        SELECT NEW.parent_id
        UNION
        SELECT t.parent_id FROM tasks t JOIN up ON t.id=up.id AND t.project_id IS NEW.project_id WHERE t.parent_id IS NOT NULL)
      SELECT 1 FROM up WHERE id=NEW.id))
BEGIN SELECT RAISE(ABORT,'A Task parent chain cannot contain a cycle or leave its owning scope'); END""",
    # ``relocation_permits`` holds only inside ``UnitOfWork.relocating``.
    """CREATE TRIGGER tasks_scope_identity BEFORE UPDATE OF id,project_id,created_by,created_at ON tasks
WHEN (NEW.id IS NOT OLD.id OR NEW.project_id IS NOT OLD.project_id OR NEW.created_by IS NOT OLD.created_by
  OR NEW.created_at IS NOT OLD.created_at)
 AND NOT (NEW.id IS OLD.id AND NEW.created_by IS OLD.created_by AND NEW.created_at IS OLD.created_at
  AND NEW.project_id IS NOT OLD.project_id AND relocation_permits(OLD.project_id,NEW.project_id,OLD.id))
BEGIN SELECT RAISE(ABORT,'A Task keeps its identity, owning scope and creator'); END""",
    """CREATE TRIGGER tasks_keep_discussion BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM thread_messages WHERE project_id IS OLD.project_id AND item_type='task' AND item_id=OLD.id)
BEGIN SELECT RAISE(ABORT,'A Task with a discussion is retained'); END""",
    *(f"""CREATE TRIGGER {table}_task_scope BEFORE INSERT ON {table}
WHEN NEW.item_type='task' AND NOT EXISTS (SELECT 1 FROM tasks WHERE project_id IS NEW.project_id AND id=NEW.item_id)
BEGIN SELECT RAISE(ABORT,'A Task {noun} belongs to a Task in the same owning scope'); END"""
      for table, noun in (("thread_messages", "discussion"), ("thread_follows", "follow"))),
    """CREATE TRIGGER tasks_latest_done_insert AFTER INSERT ON tasks
WHEN NEW.status='done' AND NEW.latest_completed_at IS NULL
BEGIN UPDATE tasks SET latest_completed_at=NEW.updated_at WHERE project_id IS NEW.project_id AND id=NEW.id; END""",
    """CREATE TRIGGER tasks_latest_done_update AFTER UPDATE OF status ON tasks
WHEN NEW.status='done' AND OLD.status!='done' AND NEW.latest_completed_at IS OLD.latest_completed_at
BEGIN UPDATE tasks SET latest_completed_at=NEW.updated_at WHERE project_id IS NEW.project_id AND id=NEW.id; END""",
    # The first time that a Task of a project was done, for reports.
    """CREATE TABLE task_completions (
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY(project_id,task_id)
)""",
    *(f"""CREATE TRIGGER task_first_done_{event} ON tasks
WHEN NEW.project_id IS NOT NULL AND NEW.status='done'{condition}
BEGIN
    INSERT OR IGNORE INTO task_completions VALUES(NEW.project_id,NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END""" for event, condition in (("insert AFTER INSERT", ""), ("update AFTER UPDATE OF status", " AND OLD.status!='done'"))),
    # One reminder for each time a Task is snoozed, also when two reconcilers run at once.
    """CREATE TABLE task_snooze_wakes (
    project_id TEXT,
    task_id TEXT NOT NULL,
    snooze_generation INTEGER NOT NULL CHECK(snooze_generation >= 1),
    snoozed_until TEXT NOT NULL,
    event_id INTEGER REFERENCES inbox_events(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(project_id,task_id,snooze_generation),
    FOREIGN KEY(project_id,task_id) REFERENCES tasks(project_id,id)
)""",
    "CREATE UNIQUE INDEX task_snooze_wakes_global_key ON task_snooze_wakes(task_id,snooze_generation) WHERE project_id IS NULL",
    """CREATE TRIGGER task_snooze_wakes_immutable BEFORE UPDATE ON task_snooze_wakes
WHEN NOT (NEW.project_id IS NOT OLD.project_id AND NEW.task_id IS OLD.task_id AND NEW.snooze_generation IS OLD.snooze_generation
  AND NEW.snoozed_until IS OLD.snoozed_until AND NEW.event_id IS OLD.event_id AND NEW.created_at IS OLD.created_at
  AND relocation_permits(OLD.project_id,NEW.project_id,OLD.task_id))
BEGIN SELECT RAISE(ABORT,'A recorded snooze wake is immutable'); END""",
    """CREATE TRIGGER task_snooze_wakes_keep BEFORE DELETE ON task_snooze_wakes
BEGIN SELECT RAISE(ABORT,'A recorded snooze wake is retained'); END""",
    # ``task_created_at`` tells a moved Task from another one that has had the same id.
    """CREATE TABLE task_moves (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    move_id TEXT NOT NULL CHECK(length(move_id)=36),
    task_id TEXT NOT NULL,
    source_project_id TEXT REFERENCES projects(id),
    destination_project_id TEXT NOT NULL REFERENCES projects(id),
    task_created_at TEXT NOT NULL,
    previous_parent_id TEXT,
    revision_before INTEGER NOT NULL CHECK(revision_before >= 1),
    revision_after INTEGER NOT NULL CHECK(revision_after > revision_before),
    actor_id TEXT NOT NULL REFERENCES principals(id),
    moved_at TEXT NOT NULL,
    UNIQUE(move_id,task_id),
    CHECK(source_project_id IS NOT destination_project_id)
)""",
    f"CREATE INDEX {TASK_MOVE_ID_NOCASE_INDEX} ON task_moves(task_id COLLATE NOCASE)",
    "CREATE INDEX task_moves_source ON task_moves(source_project_id,task_id,seq)",
    "CREATE INDEX task_moves_destination ON task_moves(destination_project_id,task_id,seq)",
    """CREATE TRIGGER task_moves_immutable_update BEFORE UPDATE ON task_moves
BEGIN SELECT RAISE(ABORT,'A recorded Task move is immutable'); END""",
    """CREATE TRIGGER task_moves_keep BEFORE DELETE ON task_moves
BEGIN SELECT RAISE(ABORT,'A recorded Task move is retained'); END""",
)
TABLES = {
    "tasks": TableSpec(("project_id", "id"), "project_id"),
    "task_completions": TableSpec(("project_id", "task_id"), "project_id", False, None),
    "task_snooze_wakes": TableSpec(("project_id", "task_id", "snooze_generation"), "project_id", False, None),
    "task_moves": TableSpec(("seq",), mutable=False, revision_column=None),
}


def storage_contribution() -> StorageContribution:
    # The host's ``project_configs`` has the field definitions of each scope, in its domain ``tasks``.
    return StorageContribution("tasks", {**TABLES, **outcome_schema.TABLES}, schema=SCHEMA + outcome_schema.SCHEMA,
                               required_tables=frozenset({"project_configs"}))
