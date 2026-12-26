from qorqut_operations.contracts import DomainError, new_id
from .store import active_principal

MAX_BODY = 16000


def deliver_owner_message(uow, *, owner_id, agent_id, body, created_at, message_id=None, summary=None):
    """Only for text whose sender the bridge has authenticated. Returns ``(message_id, event_id)``."""
    installation = uow.repository("installation").get("service")
    if not installation:
        raise DomainError("operation_unavailable", "Installation identity is missing")
    if installation["owner_principal_id"] != owner_id:
        raise DomainError("owner_binding_mismatch", "The installation owner is not the owner the Telegram bridge is bound to")
    profile = uow.repository("agent_profiles", project_id=None).get(agent_id)
    if not (active_principal(uow, owner_id) and active_principal(uow, agent_id, "agent") and profile and profile["status"] == "active"):
        raise DomainError("agent_unavailable", "The owner or the target agent is not active")
    if not body or len(body) > MAX_BODY:
        raise DomainError("validation_error", "A canonical message needs 1-16000 characters")
    message_id = message_id or new_id()

    def insert(table, **values):
        return uow.connection.execute(f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})",
                                      tuple(values.values())).lastrowid
    event_id = insert("inbox_events", source_type="agent_messages", source_id=message_id, actor_id=owner_id,
                      event_type="direct_message", summary=(summary or body)[:160], created_at=created_at)
    insert("agent_messages", id=message_id, event_id=event_id, sender_id=owner_id, recipient_id=agent_id, thread_id=message_id,
           body=body, created_at=created_at, current_sender_id=owner_id, current_recipient_id=agent_id)
    insert("inbox_deliveries", agent_id=agent_id, event_id=event_id)
    return message_id, event_id
