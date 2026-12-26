from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

CATEGORIES = ("global-systems", "global-operational", "project-operational")
ORIGINS = ("manual", "agent", "automatic", "legacy")


def _refuse(name, event, table, message, when=""):
    return f"CREATE TRIGGER {name} BEFORE {event} ON {table}\n{when}BEGIN SELECT RAISE(ABORT,'{message}'); END"


def _item_scope(kind, noun):
    """Keeps the tags or follows of an Action, which other packages store, in the scope of the Action."""
    return _refuse(f"{kind}_action_scope", "INSERT", kind, f"An Action {noun} belongs to an Action in the same owning scope",
                   "WHEN NEW.item_type='action' AND NOT EXISTS (SELECT 1 FROM action_logs WHERE project_id IS NEW.project_id "
                   "AND id=NEW.item_id)\n")


SCHEMA = (
    """CREATE TABLE action_logs (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    category TEXT CHECK (category IS NULL OR category IN ('global-systems','global-operational','project-operational')),
    action_text TEXT NOT NULL CHECK (length(trim(action_text)) > 0),
    performed_by TEXT REFERENCES principals(id),
    recorded_by TEXT NOT NULL REFERENCES principals(id),
    origin TEXT NOT NULL CHECK (origin IN ('manual','agent','automatic','legacy')),
    occurred_at TEXT NOT NULL,
    occurred_date TEXT,
    occurred_hour INTEGER CHECK (occurred_hour IS NULL OR occurred_hour BETWEEN 0 AND 23),
    time_precision TEXT NOT NULL DEFAULT 'instant' CHECK (time_precision IN ('instant','hour','day')),
    time_zone TEXT NOT NULL DEFAULT 'UTC',
    refs_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(refs_json)),
    related_objects_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(related_objects_json)),
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (origin <> 'legacy' OR category = 'project-operational'),
    PRIMARY KEY (project_id, id)
)""",
    "CREATE UNIQUE INDEX action_logs_id ON action_logs(id)",
    "CREATE INDEX action_logs_occurrence ON action_logs(occurred_at, id)",
    "CREATE INDEX action_logs_occurred_date ON action_logs(occurred_date, id)",
    """CREATE TABLE action_projects (
    action_id TEXT NOT NULL REFERENCES action_logs(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (action_id, project_id)
)""",
    "CREATE INDEX action_projects_project ON action_projects(project_id, action_id)",
    """CREATE TABLE action_revisions (
    project_id TEXT REFERENCES projects(id),
    action_id TEXT NOT NULL REFERENCES action_logs(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    operation TEXT NOT NULL CHECK (operation IN ('add','edit','remove')),
    snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json) AND json_type(snapshot_json) = 'object'),
    recorded_by TEXT NOT NULL REFERENCES principals(id),
    performed_by TEXT REFERENCES principals(id),
    provenance_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(provenance_json)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (action_id, revision),
    CHECK ((operation = 'add') = (revision = 1))
)""",
    "CREATE INDEX action_revisions_scope ON action_revisions(project_id, action_id, revision)",
    _refuse("action_logs_identity_guard", "UPDATE", "action_logs",
            "Action identity, origin, attribution and recording time are immutable",
            """WHEN NEW.project_id IS NOT OLD.project_id OR NEW.id IS NOT OLD.id
    OR NEW.origin IS NOT OLD.origin OR NEW.created_at IS NOT OLD.created_at OR NEW.recorded_by IS NOT OLD.recorded_by
    OR NEW.performed_by IS NOT OLD.performed_by
"""),
    _refuse("action_logs_withdrawn_final", "UPDATE", "action_logs",
            "A withdrawn Action keeps its history and accepts no later change", "WHEN OLD.withdrawn = 1\n"),
    _refuse("action_logs_delete_guard", "DELETE", "action_logs", "Actions are not deleted"),
    _refuse("action_projects_insert_guard", "INSERT", "action_projects",
            "Only a current project-operational Action has project links",
            """WHEN (SELECT category FROM action_logs WHERE id=NEW.action_id) IS NOT 'project-operational'
    OR (SELECT withdrawn FROM action_logs WHERE id=NEW.action_id) = 1
"""),
    _refuse("action_projects_delete_guard", "DELETE", "action_projects", "A withdrawn Action keeps its project links",
            "WHEN (SELECT withdrawn FROM action_logs WHERE id=OLD.action_id) = 1\n"),
    _refuse("action_revisions_current", "INSERT", "action_revisions",
            "An Action revision records the Action''s current revision in its owning scope",
            """WHEN NOT EXISTS (SELECT 1 FROM action_logs WHERE id=NEW.action_id AND project_id IS NEW.project_id
    AND revision=NEW.revision)
"""),
    _refuse("action_revisions_immutable", "UPDATE", "action_revisions", "Action revisions are immutable"),
    _refuse("action_revisions_keep", "DELETE", "action_revisions", "Action revisions are retained"),
    _item_scope("item_tags", "tag"),
    _item_scope("thread_follows", "follow"),
)
TABLES = {
    "action_logs": TableSpec(("project_id", "id"), "project_id"),
    "action_projects": TableSpec(("action_id", "project_id"), revision_column=None),
    "action_revisions": TableSpec(("action_id", "revision"), "project_id", False, None),
}


def storage_contribution() -> StorageContribution:
    return StorageContribution("actions", TABLES, schema=SCHEMA, required_tables=frozenset({"item_tags", "tasks", "thread_follows"}),
                               immutable_fields={"action_logs": frozenset({"origin", "recorded_by", "performed_by"})})
