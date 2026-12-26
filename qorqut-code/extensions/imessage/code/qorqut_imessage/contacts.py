from __future__ import annotations

from datetime import datetime, timezone

from qorqut.extension_contacts import ContactTime
from qorqut_operations.contracts import DomainError

from .operations import NOT_SET_UP


def read(operations, addresses, since):
    """When each phone number's or email address's own chat last had a message; groups and private chats give none."""
    if operations.settings() is None:
        raise DomainError("operation_unavailable", NOT_SET_UP)
    wanted = {who.value: who for who in addresses if who.kind in ("phone", "email")}
    client, found = operations.messages(), []
    request = {"action": "chats", "since": int(since.timestamp()), "limit": 100}
    while wanted:
        page = client.read(request)
        for chat in page["chats"]:
            identity = chat["id"].lower()
            if identity in wanted and not chat["is_group"] and not chat.get("send_only"):
                when = datetime.fromtimestamp(chat["last_message_at"], timezone.utc)
                found.append(ContactTime(wanted[identity], when))
        if "next_after" not in page:
            break
        request["after_chat"] = page["next_after"]
    return found
