from qorqut_operations import crm
from qorqut_operations.storage.assembly import StorageContribution


def _crm(table):
    spec = crm.TABLES[table]
    return tuple(dict.fromkeys((spec.scope_column, *spec.keys))) if spec.scope_column else spec.keys


OWNER = "operational_feed"
_ITEM = ("project_id", "item_type", "item_id")
# table -> (columns kept as the row's identity, captured events). The other CRM tables bring their own triggers.
CAPTURED = {
    "signoff_source_links": (("id", "source_type", "source_id", "source_project_id", "signoff_id"),
                             ("insert", "update", "delete")),
    "signoff_report_tasks": (("signoff_id", "task_id", "task_project_id"), ("insert", "update", "delete")),
    "signoff_about_tasks": (("id", "signoff_id", "task_id"), ("insert", "update", "delete")),
    "timeline_entries": (_ITEM, ("insert", "update")),
    "timeline_questions": (_ITEM, ("insert", "update")),
    "tasks": (("project_id", "id"), ("insert", "update", "delete")),
    "thread_messages": (_ITEM, ("insert",)),
    "thread_follows": (_ITEM, ("insert", "update")),
    "item_tags": (_ITEM, ("insert", "delete")),
    "action_logs": (("project_id", "id"), ("insert", "update")),
    "action_projects": (("project_id", "action_id"), ("insert", "delete")),
    "crm_activity_events": (_crm("crm_activity_events"), ("insert",)),
}


def _trigger(table, columns, event):
    before, after = ("NULL" if event == absent else
                     "json_object(" + ",".join(f"'{column}',{row}.{column}" for column in columns) + ")"
                     for row, absent in (("OLD", "insert"), ("NEW", "delete")))
    return (f"CREATE TRIGGER inbox_capture_{table}_{event} AFTER {event.upper()} ON {table}\n"
            "BEGIN INSERT INTO inbox_changes(source_type,action,actor_id,before_json,after_json)\n"
            f"VALUES('{table}','{event}',inbox_actor(),{before},{after}); END")


def capture_contribution():
    return StorageContribution(
        OWNER, required_tables=frozenset({"inbox_changes", *CAPTURED}),
        schema=tuple(_trigger(table, columns, event) for table, (columns, events) in CAPTURED.items() for event in events))
