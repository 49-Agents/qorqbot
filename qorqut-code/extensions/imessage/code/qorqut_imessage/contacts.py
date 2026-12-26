"""iMessage as a source of Qorqbot's contact-times door (``qorqut.extension_contacts``): when the newest message of a phone
number's or an email address's own chat was. Only the chat list is read. A group never counts, and a chat the owner hid or
made send-only gives no time."""

from __future__ import annotations

from datetime import datetime, timezone

from qorqut.extension_contacts import ContactTime
from qorqut_operations.contracts import DomainError

from .operations import NOT_SET_UP


def read(operations, addresses, since):
    if operations.settings() is None:
        raise DomainError("operation_unavailable", NOT_SET_UP)
    wanted = {who.value: who for who in addresses if who.kind in ("phone", "email")}
    client, found = operations.messages(), []
    request = {"action": "chats", "since": int(since.timestamp()), "limit": 100}
    while wanted:
        page = client.read(request)
        found += [ContactTime(wanted[chat["id"].lower()], datetime.fromtimestamp(chat["last_message_at"], timezone.utc))
                  for chat in page["chats"] if chat["id"].lower() in wanted and not chat["is_group"] and not chat.get("send_only")]
        if "next_after" not in page:
            break
        request["after_chat"] = page["next_after"]
    return found
