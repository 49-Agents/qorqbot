"""The host puts these runs of statements at their positions in its own ``inbox`` contribution, together with the SQL function
``inbox_actor()``, by which the capture triggers name who writes."""

from qorqut_operations.history_exports import (PRIVATE_EXCLUDED, TECHNICAL_EXCLUDED, HistoryContribution, Integer, TableClassification,
                                               TableExport, Text)
from qorqut_operations.records.locate import marks
from qorqut_operations.storage.specs import TableSpec, capture_triggers

TABLE_SPECS = {
    "agent_messages": TableSpec(("id",), "project_id", False, None),
    "broadcasts": TableSpec(("id",), "project_id", revision_column=None),
    "broadcast_deliveries": TableSpec(("broadcast_id", "occurrence", "recipient_id"), "project_id", revision_column=None),
    "inbox_changes": TableSpec(("id",), revision_column=None),
}
CHANGE_SCHEMA = ("""CREATE TABLE inbox_changes (
 id INTEGER PRIMARY KEY AUTOINCREMENT, source_type TEXT NOT NULL,
 action TEXT NOT NULL, actor_id TEXT, before_json TEXT, after_json TEXT
)""",)

CAPTURE_SCHEMA = (
    *capture_triggers("signoffs", "review_project_id id category proposer_agent_id state decision_json apply_result_json error_json "
                                 "execution_json preview_json status_revision"),
    *capture_triggers("signoff_attention", "signoff_id notify urgent blocking reason deadline revision"),
    *capture_triggers("agent_profiles", "agent_id name status profile_json revision"),
    *capture_triggers("project_person_details", "project_id principal_id details_json revision"))
PRINCIPAL_CAPTURE_SCHEMA = capture_triggers("principals", "id kind display_name active revision")
RELATIONSHIP_CAPTURE_SCHEMA = capture_triggers(
    "relationships", "project_id id from_type from_id to_type to_id role context created_by revision", ("delete", "insert", "update"))
BROADCAST_SCHEMA = (
    """CREATE TABLE broadcasts (
 id TEXT PRIMARY KEY,
 project_id TEXT REFERENCES projects(id),
 sender_id TEXT NOT NULL REFERENCES principals(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 delivery TEXT NOT NULL CHECK(delivery IN ('inbox','input')),
 message TEXT NOT NULL CHECK(length(message) BETWEEN 1 AND 16000),
 recipients_json TEXT NOT NULL CHECK(json_valid(recipients_json)),
 created_at TEXT NOT NULL
)""",
    """CREATE TABLE broadcast_deliveries (
 broadcast_id TEXT NOT NULL REFERENCES broadcasts(id),
 occurrence INTEGER NOT NULL CHECK(occurrence > 0),
 recipient_id TEXT NOT NULL REFERENCES principals(id),
 project_id TEXT REFERENCES projects(id),
 state TEXT NOT NULL CHECK(state IN ('pending','delivered','unavailable','denied','uncertain','failed')),
 payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
 message_id TEXT REFERENCES agent_messages(id),
 detail TEXT,
 created_at TEXT NOT NULL,
 finished_at TEXT,
 PRIMARY KEY(broadcast_id,occurrence,recipient_id)
)""",
    "CREATE INDEX broadcast_delivery_pending ON broadcast_deliveries(state,created_at)",
)
MESSAGE_SCHEMA = (
    """CREATE TABLE "agent_messages" (
 id TEXT PRIMARY KEY,
 event_id INTEGER NOT NULL UNIQUE REFERENCES inbox_events(id),
 project_id TEXT REFERENCES projects(id),
 sender_id TEXT NOT NULL REFERENCES principals(id),
 recipient_id TEXT NOT NULL REFERENCES principals(id),
 reply_to TEXT REFERENCES agent_messages(id),
 thread_id TEXT NOT NULL REFERENCES agent_messages(id),
 body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 24000),
 created_at TEXT NOT NULL,
 summary TEXT,
 current_sender_id TEXT NOT NULL REFERENCES principals(id),
 current_recipient_id TEXT NOT NULL REFERENCES principals(id)
)""",
    *(f"CREATE INDEX agent_messages_{name} ON agent_messages({name}_id,event_id)"
      for name in ("sender", "recipient", "thread", "current_sender", "current_recipient")),
    """CREATE TRIGGER agent_messages_immutable_update BEFORE UPDATE ON agent_messages
WHEN NEW.id IS NOT OLD.id OR NEW.event_id IS NOT OLD.event_id OR NEW.project_id IS NOT OLD.project_id
 OR NEW.sender_id IS NOT OLD.sender_id OR NEW.recipient_id IS NOT OLD.recipient_id
 OR NEW.reply_to IS NOT OLD.reply_to OR NEW.thread_id IS NOT OLD.thread_id OR NEW.body IS NOT OLD.body
 OR NEW.created_at IS NOT OLD.created_at OR NEW.summary IS NOT OLD.summary BEGIN
 SELECT RAISE(ABORT,'Agent messages are immutable'); END""",
    """CREATE TRIGGER agent_messages_immutable_delete BEFORE DELETE ON agent_messages BEGIN
 SELECT RAISE(ABORT,'Agent messages are immutable'); END""",
)
CLASSIFICATIONS = (
    *(TableClassification(table, PRIVATE_EXCLUDED, "Private direct conversations and their delivery/projection metadata remain excluded.")
      for table in ("agent_messages", "broadcasts", "broadcast_deliveries")),
    TableClassification("inbox_changes", TECHNICAL_EXCLUDED, "Transient mutation, claim, scheduling and observer machinery; "
                        "authoritative record state is exported separately."))

# A closed list, so that a new source never exports private summaries by itself.
_EXPORTED = ("task", "tasks", "action", "action_logs", "signoff", "signoffs", "table", "data_tables", "document", "documents",
             "routine", "routines")
_OF_ITEMS = f"source_type IN {marks(_EXPORTED)}"


def _export(table, key, where, **columns):
    return TableExport(table, columns, key, selector=lambda uow, request: request.select(uow, where, _EXPORTED))


_TEXT, _OPTIONAL, _NUMBER = Text(), Text(nullable=True), Integer()
HISTORY_CONTRIBUTION = HistoryContribution("host.inbox", exports=(
    _export("inbox_events", ("id",), _OF_ITEMS, id=_NUMBER, project_id=_OPTIONAL, source_type=_TEXT, source_id=_TEXT,
            source_revision=Integer(nullable=True), actor_id=_OPTIONAL, event_type=_TEXT, summary=_TEXT, created_at=_TEXT),
    _export("inbox_deliveries", ("agent_id", "event_id"), f"event_id IN (SELECT id FROM inbox_events WHERE {_OF_ITEMS})",
            agent_id=_TEXT, event_id=_NUMBER, acknowledged_at=_OPTIONAL, outcome=_OPTIONAL, required=_NUMBER),
    _export("inbox_subscriptions", ("id",), _OF_ITEMS, id=_TEXT, agent_id=_TEXT, project_id=_OPTIONAL, source_type=_TEXT,
            source_id=_TEXT, include_related=_NUMBER, created_at=_TEXT)))
