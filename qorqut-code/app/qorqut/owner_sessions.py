from copy import deepcopy
import hashlib
import json
import secrets

from qorqut_operations.contracts import DomainError, new_id, utc_now

PURPOSE = "owner_session"
METADATA_VERSION = 1
CONFIG_KEY = "owner_sessions"

READ_OPERATIONS = frozenset({
    "operations_describe", "owner_session_bootstrap", "context_list", "context_search", "context_get", "context_home",
    "context_object", "context_expand", "context_find", "personal_get", "context_people_list", "context_people_get",
    "context_maps_get", "context_items_list", "context_items_get", "context_navigation_get", "context_graph_get",
    "context_reviews_list", "context_reviews_history", "relationship_roles_list", "relationships_list",
    "relationships_get", "tables_list", "tables_get", "tables_rows_list", "tables_history", "crm_entries_list",
    "tables_thread_get", "crm_activity_list", "data_uploads_list", "data_uploads_get", "content_list", "content_get",
    "notes_list", "notes_get", "assets_list", "assets_get", "actions_list", "actions_get", "actions_config_get",
    "tags_list", "project_progress_get", "environment_list", "environment_get", "project_config_get", "tasks_list",
    "tasks_get", "tasks_notes_list", "tasks_thread_get", "tasks_config_get", "assignees_list", "signoffs_list",
    "signoffs_get", "signoffs_notes_list", "owner_conversation_get", "agents_messages_list",
    "agents_message_recipients",
})

# saves the owner asked for, under the ordinary human-owner policy without Signoff; no shared-discussion notes
WRITE_OPERATIONS = frozenset({
    "owner_conversation_send", "tasks_create", "tasks_update", "tasks_assign", "tasks_complete", "tasks_config_update",
    "context_edit", "context_instruct", "context_upload", "context_items_archive", "materials_update",
    "context_review", "context_review_reopen", "relationships_create", "relationships_update",
    "relationships_remove", "tables_create", "tables_update", "tables_rows_write", "tables_history_retry",
    "crm_entries_add", "crm_entries_update", "crm_entries_remove", "data_uploads_upload", "assets_upload",
    "assets_update", "assets_delete", "notes_create", "notes_register", "notes_update", "notes_delete",
    "notes_upload", "actions_record", "project_config_update", "project_config_patch", "environment_set",
    "agents_message_send",
})

# owner-only in the normal registry: the audited exceptions the owner route may expose
OWNER_ROUTE_OPERATIONS = frozenset({"context_instruct"})
CATALOG = (READ_OPERATIONS | WRITE_OPERATIONS | OWNER_ROUTE_OPERATIONS
           | frozenset({"operations_batch", "operations_describe"}))


def validate_section(section):
    if not (isinstance(section, dict) and set(section) <= {"enabled", "revision"}
            and isinstance(section.get("enabled"), bool)
            and ("revision" not in section or type(section["revision"]) is int and section["revision"] >= 1)):
        raise DomainError("validation_error",
                          "owner_sessions accepts enabled (boolean) and revision (positive integer) only")


def prepare_owner_sessions(config, previous, *, principal_kind):
    if CONFIG_KEY in config:
        if principal_kind != "human" and config[CONFIG_KEY] != previous.get(CONFIG_KEY):
            raise DomainError("forbidden", "Owner-session enablement is owner-managed")
        validate_section(config[CONFIG_KEY])
    elif CONFIG_KEY in previous:
        config[CONFIG_KEY] = deepcopy(previous[CONFIG_KEY])


PROTECTED_CONFIGURATION_KEYS = frozenset({
    CONFIG_KEY, "delegation", "identity", "id", "slug", "workspace", "owner_principal_id", "registered_paths",
    "permissions", "grants", "role", "plugins", "tool_policy", "agent_policy", "registered_agents",
})


def protect_owner_session_configuration(config, previous, *, owner_session=False, explicit_deletions=()):
    """In an owner session, protected settings are restored when omitted and refused when altered."""
    if not owner_session:
        return
    previous = previous if isinstance(previous, dict) else {}
    deletions = set(explicit_deletions)
    for key in PROTECTED_CONFIGURATION_KEYS:
        refusal = None
        if key in deletions:
            refusal = f"Owner sessions cannot delete protected project setting: {key}"
        elif key not in previous:
            if key in config:
                refusal = f"Owner sessions cannot introduce protected project setting: {key}"
        elif key in config and config[key] != previous[key]:
            refusal = f"Owner sessions cannot change protected project setting: {key}"
        else:
            config[key] = deepcopy(previous[key])
        if refusal:
            raise DomainError("forbidden", refusal)


def enabled(config_json):
    section = config_json.get(CONFIG_KEY) if isinstance(config_json, dict) else None
    return isinstance(section, dict) and section.get("enabled") is True


def credential_binding(metadata_json):
    metadata = metadata_json
    if not isinstance(metadata, dict):
        try:
            metadata = json.loads(metadata_json or "{}")
        except (ValueError, TypeError):
            return None
    if (isinstance(metadata, dict) and metadata.get("purpose") == PURPOSE
            and metadata.get("version") == METADATA_VERSION and isinstance(metadata.get("project_id"), str)):
        return metadata
    return None


def issue_credential(database, *, project_id, label, endpoint=None, roots=None):
    """Returns a new token and revokes this label's earlier ones; endpoint and roots are diagnostics only."""
    from qorqut_operations.application.engine import Application

    if not isinstance(label, str) or not label.strip() or len(label) > 200 or "\n" in label:
        raise DomainError("validation_error", "A short machine label is required")
    label, token = label.strip(), secrets.token_urlsafe(48)
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        installation = uow.repository("installation").get("service")
        owner_id = installation["owner_principal_id"] if installation else None
        owner = uow.repository("principals").get(owner_id) if owner_id else None
        if owner is None or owner["kind"] != "human" or not owner["active"]:
            raise DomainError("unauthenticated", "An active installation owner must be registered")
        project = uow.repository("projects").get(project_id, required=True)
        if project["archived_at"]:
            raise DomainError("project_archived", "Owner sessions cannot be issued for an archived project")
        if not enabled(project["config_json"]):
            raise DomainError("forbidden", "Owner sessions are not enabled for this project")
        live = uow.connection.execute(
            "SELECT id, metadata_json, revision FROM credentials WHERE principal_id=? AND revoked_at IS NULL",
            (owner_id,)).fetchall()
        for row in live:
            binding = credential_binding(row["metadata_json"])
            if binding and binding["project_id"] == project_id and binding.get("label") == label:
                uow.repository("credentials").update(row["id"], {"revoked_at": utc_now()}, expected_revision=row["revision"])
        metadata = {"purpose": PURPOSE, "version": METADATA_VERSION, "project_id": project_id, "label": label}
        if endpoint is not None:
            metadata["endpoint"] = str(endpoint)
        if roots:
            metadata["roots"] = list(map(str, roots))
        uow.repository("credentials").insert({"id": new_id(), "principal_id": owner_id,
                            "token_hash": hashlib.sha256(token.encode()).hexdigest(), "metadata_json": metadata})
    return token
