"""The typed attributes of a Task, which ``fields_json`` holds beside its custom fields."""

from copy import deepcopy
import unicodedata

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations import owner_text
from qorqut_operations.contracts import DomainError
from qorqut_operations.errors import require
from .record_types import TYPE_ID

TYPES = ("task", "story", "customer", "email")
# The two engine-owned keys of ``fields_json``; no custom field can have such a name.
KEY, LINKS = "$task", "$task_links"
CUSTOMER_KINDS = ("person", "company")
STATE_LIMIT = 120
PROFILE_LIMITS = {**dict.fromkeys(("company", "contact_name", "email", "phone", "website"), 500), "notes": 20000}
LINE_LIMIT = 240
MAXIMUM_LINKS = 100
DEFAULTS = {"task_type": "task", "overview": "", "email_conversation_id": None, "customer_kind": None, "customer_state": "",
            "customer_profile": {}, "status_line": "", "next_step": "", "record_type": None}
# Older rows may hold them: they are valid there, but nothing reads them and no write keeps them.
RETIRED_ATTRIBUTES = {"plan", "plan_template", "queue_rank"}
# Stored with any attribute that is not at its default. The others are stored only while they are not at theirs.
STORED_ALWAYS = ("task_type", "overview", "email_conversation_id")
LINES = ("status_line", "next_step")
IDENTIFIER = owner_text.RECORD_ID

KIND_SCHEMA = {"anyOf": [{"enum": [*CUSTOMER_KINDS]}, {"type": "null"}],
               "description": instruction_text('types-person-or-company-for-a-customer-a-new')}
# The length counts before white space is normalized, so it is above the limit of the label. So it is for the lines below.
STATE_SCHEMA = {"type": "string", "maxLength": 1000, "description": instruction_text('types-free-text-customer-label-of-at-most-120')}
PROFILE_SCHEMA = {"type": "object", "additionalProperties": False,
                  "properties": {name: {"type": "string", "maxLength": limit} for name, limit in PROFILE_LIMITS.items()},
                  "description": instruction_text('types-customer-contact-profile-replaced-as-a-whole-the')}
# Literal descriptions: an installed instruction catalog without their keys would keep the engine from starting.
STATUS_LINE_SCHEMA = {"type": "string", "maxLength": 1000, "description": (
    f"Where this Task stands now, in one plain sentence of at most {LINE_LIMIT} characters written for the owner. Replaced as a "
    "whole; it is the text shown for the Task, so do not repeat it elsewhere. No record identifiers. Empty clears it.")}
NEXT_STEP_SCHEMA = {"type": "string", "maxLength": 1000, "description": (
    f"The one pending action on this Task and who takes it, at most {LINE_LIMIT} characters. Replaced as a whole; empty when "
    "nothing is pending.")}
RECORD_TYPE_SCHEMA = {"anyOf": [{"type": "string", "pattern": TYPE_ID.pattern}, {"type": "null"}], "description": (
    "A record type an extension adds, by its id from tasks_config_get record_types. It sets task_type to the type's base. Its "
    "extra fields go in fields, together with the Task's other custom fields, because fields is replaced as a whole. Null clears it.")}
# For the steps of workflows: the argument that names the target of each check, and the longest value of each kind of target.
CHECK_TARGETS = {"review": None, "signoff": "signoff_id", "task": "task_id", "file": "path", "tool": "tool"}
TARGET_LIMITS = {"signoff_id": 100, "task_id": 100, "path": 1000, "document_id": 100}


def normalize_state(value):
    return " ".join(value.split())


def state_key(value):
    """Equal for labels that differ only in white space, letter case or Unicode form."""
    folded = unicodedata.normalize("NFKC", normalize_state(value)).casefold()
    return normalize_state(unicodedata.normalize("NFKC", folded))


def attributes(task):
    stored = task.get("fields_json", {}).get(KEY)
    known = {name: stored[name] for name in DEFAULTS if name in stored} if isinstance(stored, dict) else {}
    return deepcopy({**DEFAULTS, **known})


def custom_fields(task):
    return {name: value for name, value in task["fields_json"].items() if name not in (KEY, LINKS)}


def apply_attributes(current, edits, states=()):
    """Moves the typed attributes and the custom ``fields`` from ``edits`` into the row ``current``. ``states`` are the Customer
    states known in the scope: an equal label takes their spelling."""
    before = attributes(current)
    given = {name: edits.pop(name) for name in DEFAULTS if name in edits}
    values = {**before, **given}
    if values["task_type"] != "email" and "email_conversation_id" not in given:
        values["email_conversation_id"] = None
    if values["task_type"] == "customer" and values["customer_kind"] is None and "customer_kind" not in given:
        values["customer_kind"] = "person"
    if isinstance(given.get("customer_state"), str):
        label = normalize_state(given["customer_state"])
        values["customer_state"] = next((known for known in states if state_key(known) == state_key(label)), label)
    for name in LINES:
        if isinstance(given.get(name), str):
            values[name] = normalize_state(given[name])
    # Only a new line is checked, so that a Task with a line from before the rule can still be written.
    problem = owner_text.problem(values["status_line"]) if values["status_line"] != before["status_line"] else None
    require(not problem, f"The status line is read by the owner, and {problem}: say where the work stands in words and put the "
            "detail in a working note")
    fields = edits.pop("fields") if "fields" in edits else custom_fields(current)
    require(KEY not in fields and LINKS not in fields, "Use the Task type and overview fields directly")
    links = current.get("fields_json", {}).get(LINKS)
    current["fields_json"] = deepcopy({**fields, **({LINKS: links} if links else {})})
    if values != DEFAULTS:
        current["fields_json"][KEY] = {name: value for name, value in values.items() if name in STORED_ALWAYS or value != DEFAULTS[name]}


def _validate_customer(values):
    state, profile = values["customer_state"], values["customer_profile"]
    if values["task_type"] != "customer":
        require(values["customer_kind"] is None and state == "" and profile == {},
                "Customer kind, state and profile belong to a Customer; clear them explicitly (customer_kind null, customer_state "
                "empty, customer_profile {}) when changing the type")
        return
    require(values["customer_kind"] in CUSTOMER_KINDS, "A Customer is a person or a company")
    require(isinstance(state, str) and state == normalize_state(state) and len(state) <= STATE_LIMIT,
            f"Customer state must be a label of at most {STATE_LIMIT} characters with single spaces")
    require(isinstance(profile, dict) and profile.keys() <= PROFILE_LIMITS.keys(),
            "Customer profile may hold only " + ", ".join(PROFILE_LIMITS))
    for name, value in profile.items():
        require(isinstance(value, str) and len(value) <= PROFILE_LIMITS[name],
                f"Customer profile {name} must be text up to {PROFILE_LIMITS[name]} characters")


def _is_link(item):
    return (isinstance(item, dict) and item.keys() == {"project_id", "task_id"} and isinstance(item["task_id"], str)
            and item["task_id"] != "" and isinstance(item["project_id"], (str, type(None))))


def validate_attributes(task):
    links, stored = task["fields_json"].get(LINKS, []), task["fields_json"].get(KEY, {})
    require(isinstance(links, list) and len(links) <= MAXIMUM_LINKS and all(map(_is_link, links)), "Invalid Task links")
    require(isinstance(stored, dict) and stored.keys() <= DEFAULTS.keys() | RETIRED_ATTRIBUTES, "Invalid Task type attributes")
    values = attributes(task)
    task_type, record_type, email = values["task_type"], values["record_type"], values["email_conversation_id"]
    require(task_type in TYPES, "Task type must be task, story, customer or email")
    require(record_type is None or isinstance(record_type, str) and TYPE_ID.fullmatch(record_type), "Invalid Task record type")
    require(isinstance(values["overview"], str) and len(values["overview"]) <= 20000, "Task overview must be text up to 20000 characters")
    if task_type == "email":
        require(isinstance(email, str) and email, "Select an email conversation for an Email Task")
    else:
        require(email is None, "Only an Email Task can bind an email conversation")
    _validate_customer(values)
    for name in LINES:
        value = values[name]
        require(isinstance(value, str) and value == normalize_state(value) and len(value) <= LINE_LIMIT,
                f"Task {name} must be one line of at most {LINE_LIMIT} characters")
    require(not IDENTIFIER.search(values["status_line"]),
            "The status line is read by the owner: name things in words, not by record identifier")
