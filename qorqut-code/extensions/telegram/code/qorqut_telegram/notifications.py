from qorqut_operations.contracts import DomainError
from .outbox import enqueue_text
from .store import FAIL_CLOSED


class OwnerNotifications:
    def __init__(self, extension):
        self.extension = extension

    def publish(self, uow, payload, service):
        """None when Telegram cannot take the reminder now, so that the host delivers it elsewhere."""
        bridge = self.extension.bridge
        if bridge is None:
            return None
        try:
            outbox = enqueue_text(bridge, uow, bridge.config.chat("urgent"), text=payload["text"].strip(), purpose="notice",
                                  source_kind="reminder_occurrence", source_key=payload["occurrence_id"])[1]
        except DomainError as exc:
            if exc.code == "operation_unavailable" or exc.code in FAIL_CLOSED:
                return None
            raise
        return {"kind": "telegram", "outbox_id": outbox["id"]}

    def admit(self, uow, row):
        try:
            occurrence = self.extension.runtime.reminders.current_occurrence(uow, row["source_key"])
        except DomainError:
            return "cancelled", "reminder_unavailable", "The reminder occurrence could not be verified"
        if occurrence is None:
            return "cancelled", "reminder_invalidated", "The reminder occurrence is no longer current"
        installation = uow.repository("installation").get("service")
        if installation and occurrence.get("recipient_id") == installation["owner_principal_id"]:
            return None
        return "cancelled", "recipient_changed", "The reminder is no longer addressed to the installation owner"
