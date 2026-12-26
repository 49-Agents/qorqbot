ITEM_TYPES = ("person", "topic", "task", "table", "agent", "material", "action", "signoff", "entity")
# A host adds the tables of its own integrations to a copy.
RESOURCE_TYPES = {"tasks": "task", "data_tables": "table", "agent_profiles": "agent", "action_logs": "action",
                  "signoffs": "signoff", "context_entities": "entity"}
RAW_KINDS = {"context_upload", "context_dump", "data_upload", "asset"}
# The read operation of a stored document kind; every other kind is read with ``context_get``.
DOCUMENT_READS = {**dict.fromkeys(("project_note", "agent_note", "journal", "project_owned_note"), "notes_get"),
                  "plan": "plans_get", "content": "content_get", "asset": "assets_get", "data_upload": "data_uploads_get"}


def document_type(row):
    stored = row["kind"]
    return stored.removeprefix("context_") if stored in ("context_topic", "context_person") else "material"
