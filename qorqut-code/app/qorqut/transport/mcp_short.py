"""The short form of a tool for Ordubashy in person, and the part of its standing instructions that says what was left out.

Only what is shown changes: the registry's schemas, validation and errors stay as they are. Something is left out only when
it is exactly what ``guide`` states, so a field or tool with a text of its own keeps it. A named field that never had its
rule is marked, so that it is not read as one that lost it."""

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.contracts import plain
from qorqut_operations.conversations import SUMMARY

from . import mcp_presentation, mcp_reads

# The fields that take one record's id, which ``guide`` names. A name not listed keeps the whole rule on its tool.
ID_FIELDS = (
    "agent_id", "application_id", "asset_id", "author_id", "binding_id", "consumer_id", "coordinator_id",
    "corrects_event_id", "counterpart_id", "document_id", "entry_id", "id", "input_id", "job_id", "link_id", "material_id",
    "merge_id", "parent_id", "performed_by", "performer", "person_id", "project", "project_id", "receipt_id",
    "relationship_id", "review_project_id", "routing_id", "session_id", "submission_id", "subscription_id",
    "supersedes_signoff_id", "table_id", "target_project_id", "thread_id", "to_agent_id", "topic_id", "upload_id",
    "version_id")
ID_RULE = plain(ID_SCHEMA)
SHORT_ID = {"type": "string"}
# The fields whose description is the same on the tools that take them.
FIELD_TEXTS = {
    "response_detail": mcp_presentation.DETAIL_SCHEMA["description"],
    "expected_revision": instruction_text('mcp-optional-for-task-writes-checked-when-given-required-when'),
    "summary": SUMMARY["description"],
    "if_read_token": mcp_reads.TOKEN_SCHEMA["description"],
}
# The description a field of the two lists above gets when it has neither a text of its own nor the shared rule.
NO_RULE = instruction_text("mcp-short-no-shared-rule")
# The paragraphs the Task tools share in their own descriptions, and the mark that stands for each.
PARAGRAPHS = (
    ("[Task scope]", instruction_text("operations-manage-tasks-in-the-selected-project-or-use")),
    ("[Task results]", instruction_text("mcp-presentation-returns-a-compact-task-index-receipt-tasks")),
)
# The fields among these that ``tool_schema`` adds itself and copies into the branches of a ``oneOf``/``anyOf``/``allOf``.
BRANCH_FIELDS = ("project_id", "review_project_id", "supersedes_signoff_id", "expected_revision", "response_detail",
                 "if_read_token")


def shortened(description, schema, instructions):
    """``(description, schema)`` of one finished tool form without what ``guide`` states; ``schema`` is not changed.
    ``instructions`` are the texts the form was finished with, so an edited text is compared as edited."""
    for mark, paragraph in PARAGRAPHS:
        description = description.replace(instructions.description(paragraph).strip(), mark)
    texts = {name: instructions.description(text) for name, text in FIELD_TEXTS.items()}
    no_rule = instructions.description(NO_RULE)

    def short(name, value):
        if name in ID_FIELDS:
            if value == ID_RULE:
                return dict(SHORT_ID)
            if value == SHORT_ID:
                return {**value, "description": no_rule}
        elif name in texts:
            if "description" not in value:
                return {**value, "description": no_rule}
            if value["description"] == texts[name]:
                return {key: item for key, item in value.items() if key != "description"}
        return value

    result, fields = dict(schema), schema.get("properties", {})
    if "properties" in schema:
        result["properties"] = {name: short(name, value) for name, value in fields.items()}
    for keyword in ("oneOf", "anyOf", "allOf"):
        if keyword in schema:
            result[keyword] = [branch if "properties" not in branch else {**branch, "properties": {
                name: short(name, value) if name in BRANCH_FIELDS and value == fields.get(name) else value
                for name, value in branch["properties"].items()}} for branch in schema[keyword]]
    return description, result


def guide(instructions):
    """The shared field rules, written from what ``shortened`` compares with."""
    fields = "\n".join(f"  - {name}: {instructions.description(text)}" for name, text in FIELD_TEXTS.items())
    marks = "\n".join(f"  - {mark} stands for: {instructions.description(paragraph).strip()}"
                      for mark, paragraph in PARAGRAPHS)
    text = instructions.description(instruction_text("mcp-short-tool-forms-leave-out-these-rules"))
    return (text.replace("{no_rule}", instructions.description(NO_RULE))
            .replace("{pattern}", ID_RULE["anyOf"][1]["pattern"]).replace("{ids}", ", ".join(ID_FIELDS))
            .replace("{fields}", fields).replace("{marks}", marks))
