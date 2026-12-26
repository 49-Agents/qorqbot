"""The stages and columns of a CRM Table. A column has values of its own, or shows a field of the Task with ``record_field``."""

from __future__ import annotations

import re

from qorqut_operations import errors

GENERAL, CRM = KINDS = ("general", "crm")
KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
CUSTOM_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
MAX_STAGES, MAX_COLUMNS, MAX_NAME = 100, 100, 200
# The Task fields that a column can show, with its type. ``fields.<id>`` is a custom field.
RECORD_FIELDS = {**dict.fromkeys((
    "title", "task_type", "status", "overview", "customer_kind", "customer_state", *(f"customer_profile.{name}" for name in (
        "company", "contact_name", "email", "phone", "website", "notes"))), "text"), "tags": "json"}
CUSTOM_PREFIX = "fields."
# By the type of a custom field.
CUSTOM_TYPES = {"string": "text", "int": "number", "bool": "boolean", "date": "date", "enum": "text"}


def require(valid, message, **details):
    errors.require(valid, message, details=details or None)


def default_columns():
    return [{"id": "record_name", "name": "Name", "type": "text", "record_field": "title"},
            {"id": "roles", "name": "Roles", "type": "json", "record_field": "tags"},
            {"id": "email", "name": "Email", "type": "text", "record_field": "customer_profile.email"}]


def config_checked(config):
    """The configuration as it is stored: names trimmed, and ``archived`` only where it is true."""
    given = config.get("stages", []) if isinstance(config, dict) and not config.keys() - {"stages"} else None
    require(isinstance(given, list), "A CRM configuration is {stages: [{id, name, archived?}]}")
    require(len(given) <= MAX_STAGES, f"A CRM supports up to {MAX_STAGES} stages")
    stages, names = {}, set()
    for stage in given:
        require(isinstance(stage, dict) and not stage.keys() - {"id", "name", "archived"}, "A stage is {id, name, archived?}")
        identity, name, archived = stage.get("id"), stage.get("name"), stage.get("archived", False)
        require(isinstance(identity, str) and KEY.fullmatch(identity), "A stage ID is a stable lowercase key")
        require(isinstance(name, str) and 1 <= len(name.strip()) <= MAX_NAME, f"A stage name is 1-{MAX_NAME} characters")
        require(type(archived) is bool, "A stage's archived flag is true or false")
        folded = " ".join(name.split()).casefold()
        require(identity not in stages and folded not in names, "Stage IDs and names must be unique", stage_id=identity)
        names.add(folded)
        stages[identity] = {"id": identity, "name": name.strip(), **({"archived": True} if archived else {})}
    return {"stages": [*stages.values()]}


def _stages(config):
    return {stage["id"]: stage for stage in (config or {}).get("stages", [])}


def stage_ids(config):
    return {*_stages(config)}


def stage_checked(config, stage_id, *, current=None):
    """The stage for an entry that is in the stage ``current``; None is no stage."""
    if stage_id is not None:
        stage = _stages(config).get(stage_id)
        require(stage is not None, "The stage is not configured on this CRM", stage_id=stage_id)
        require(not stage.get("archived") or stage_id == current,
                "The stage is retired; choose an active stage or leave it unset", stage_id=stage_id)
    return stage_id


def stage_removal_checked(before, after, referenced):
    gone = sorted((stage_ids(before) - stage_ids(after)) & {*referenced})
    require(not gone, "A referenced stage cannot be removed; move the affected entries first or retire the stage", stage_ids=gone)


def _shown_type(field, definitions):
    """The type for a column that shows ``field``. None: any, since the Task can be in another scope with other custom fields."""
    if field in RECORD_FIELDS:
        return RECORD_FIELDS[field]
    require(isinstance(field, str) and field.startswith(CUSTOM_PREFIX), "record_field is not a projectable Task field", record_field=field)
    name = field.removeprefix(CUSTOM_PREFIX)
    require(CUSTOM_NAME.fullmatch(name), "A projected custom field names an existing Task field", record_field=field)
    definition = (definitions or {}).get(name)
    return definition and CUSTOM_TYPES[definition["type"]]


def columns_validated(columns, definitions=None, *, crm):
    """``definitions`` are the custom fields of Tasks in the scope of the Table."""
    require(isinstance(columns, list) and 1 <= len(columns) <= MAX_COLUMNS, f"A table has 1-{MAX_COLUMNS} columns")
    ids, names = set(), set()
    for column in columns:
        require(isinstance(column, dict), "A column is {id, name, type}")
        identity, name, field = column["id"], column["name"].strip().casefold(), column.get("record_field")
        require(name and identity not in ids and name not in names, "Column IDs and names must be non-empty and unique")
        ids.add(identity)
        names.add(name)
        if field is not None:
            require(crm, "Only a CRM column can project a Task field", column_id=identity)
            shown = _shown_type(field, definitions)
            require(shown in (None, column["type"]), f"Column {identity} projects {field}, which is {shown}", column_id=identity)
    return [dict(column) for column in columns]


def bindings_checked(before, after):
    old = {column["id"]: column.get("record_field") for column in before}
    for column in after:
        field = column.get("record_field")
        require(old.get(column["id"], field) == field, "A column keeps its Task-field binding; add a new column instead",
                column_id=column["id"])


def local_ids(columns):
    return {column["id"] for column in columns if column.get("record_field") is None}
