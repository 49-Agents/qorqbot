from dataclasses import replace
import json

from qorqut_operations.contracts import DomainError, Principal, utc_now
from qorqut_operations.discussion import emit_event

SOURCE_TYPE = "reminders"
EVENT_TYPE = "reminder_due"
OUTBOX_SOURCE = "reminder_occurrence"
OUTSTANDING_LIMIT = 50
WITHDRAWN = "Reminder occurrence is no longer current"
POINTER_FIELDS = ("reminder_id", "occurrence_id", "revision", "text", "due_at", "time_critical", "linked_item",
                  "project_id", "creator_id")


def event_occurrence(row):
    try:
        value = json.loads(row["visibility_json"] or "{}").get("occurrence_id")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


def _own(payload, row, occurrence):
    return (isinstance(payload, dict) and payload.get("link_available") is not False and payload.get("occurrence_id") == occurrence
            and payload.get("reminder_id") == row["source_id"] and payload.get("project_id") == row["project_id"])


def current_payload(app, uow, row):
    """The payload of the event's occurrence while current. Grants no access: the caller still checks the recipient."""
    service, occurrence = getattr(app, "reminders", None), event_occurrence(row)
    if service is None or occurrence is None:
        return None
    payload = service.current_occurrence(uow, occurrence)
    return payload if _own(payload, row, occurrence) else None


def visible_payload(app, ctx, row, uow):
    service, occurrence = getattr(app, "reminders", None), event_occurrence(row)
    if service is None or occurrence is None or ctx.principal_kind != "agent":
        return None
    try:
        payload = service.visible_occurrence(ctx, uow, occurrence)
    except DomainError:
        return None
    return payload if _own(payload, row, occurrence) and payload.get("recipient_id") == ctx.principal_id else None


def pointer(payload):
    return {key: payload.get(key) for key in POINTER_FIELDS}


class ReminderDelivery:
    def __init__(self, runtime, service):
        self.runtime, self.service = runtime, service
        self.app = runtime.application

    def publish(self, uow, payload):
        """The durable receipt, or None while there is no handoff (the service offers the occurrence again)."""
        uow.require_write()
        current = self.service.current_occurrence(uow, payload["occurrence_id"])
        if current is None:
            return None
        recipient = uow.repository("principals").get(current["recipient_id"])
        if not recipient or not recipient["active"]:
            return None
        if recipient["kind"] == "agent":
            return self.inbox_receipt(uow, current)
        installation = uow.repository("installation").get("service")
        if recipient["kind"] == "human" and installation and installation["owner_principal_id"] == current["recipient_id"]:
            return self.owner_receipt(uow, current)
        return None

    def recipient_context(self, uow, agent_id):
        inbox = getattr(self.app, "inbox", None)
        if inbox is None or getattr(inbox, "resolver", None) is None:
            return None
        try:
            ctx = inbox.context(inbox.resolver.runtime_context(Principal(agent_id, "agent")), uow)
            descriptor = self.app.registry.get("inbox_list")
            if ctx.project_id is not None:
                descriptor = replace(descriptor, global_capability=None)
            return ctx if self.app.policy.resolve(ctx, descriptor, (), uow).mode == "allow" else None
        except DomainError:
            return None

    def inbox_receipt(self, uow, payload):
        recipient, occurrence = payload["recipient_id"], payload["occurrence_id"]
        ctx = self.recipient_context(uow, recipient)
        try:
            visible = self.service.visible_occurrence(ctx, uow, occurrence) if ctx is not None else None
        except DomainError:
            return None
        if visible is None or visible.get("link_available") is False:
            return None
        event_id, stale = self.outstanding(uow, recipient, payload["reminder_id"], occurrence)
        if event_id is None:
            urgency = "Time-critical reminder" if payload.get("time_critical") else "Reminder"
            # No actor: a system event, so an agent's reminder to itself is not dropped as an echo.
            event_id = emit_event(uow, project_id=payload["project_id"], source_type=SOURCE_TYPE,
                                  source_id=payload["reminder_id"], source_revision=payload["revision"], actor_id=None,
                                  event_type=EVENT_TYPE, summary=f"{urgency} due {payload['due_at']}: {payload['text']}",
                                  required=[recipient],
                                  visibility={"occurrence_id": occurrence, "due_at": payload["due_at"]})
        if event_id is None:
            return None
        self.retire(uow, recipient, stale)
        return {"kind": "inbox", "event_id": event_id}

    def outstanding(self, uow, recipient, reminder_id, occurrence):
        """``(unacknowledged event of this occurrence or None, event ids of occurrences no longer current)``."""
        found, stale = None, []
        rows = uow.connection.execute(
            "SELECT e.id,e.visibility_json FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
            "WHERE d.agent_id=? AND d.acknowledged_at IS NULL AND e.source_type=? AND e.source_id=? ORDER BY e.id LIMIT ?",
            (recipient, SOURCE_TYPE, reminder_id, OUTSTANDING_LIMIT)).fetchall()
        for row in rows:
            earlier = event_occurrence(row)
            if earlier == occurrence:
                found = row["id"]
            elif earlier is None or self.service.current_occurrence(uow, earlier) is None:
                stale.append(row["id"])
        return found, stale

    @staticmethod
    def retire(uow, recipient, event_ids):
        if event_ids:
            uow.connection.executemany(
                "UPDATE inbox_deliveries SET acknowledged_at=?,outcome=? WHERE agent_id=? AND event_id=? AND acknowledged_at IS NULL",
                [(utc_now(), WITHDRAWN, recipient, event_id) for event_id in event_ids])

    def owner_receipt(self, uow, payload):
        chosen = self.runtime.selection.owner_transport()
        return None if chosen is None else chosen[1].publish(uow, payload, self.service)
