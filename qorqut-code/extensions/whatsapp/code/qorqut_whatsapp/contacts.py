"""WhatsApp as the ``whatsapp`` source of Qorqbot's contact-times door (``qorqut.extension_contacts``).

Only the connector's chat list is read: each chat's id, its other ids and when its newest message, received or sent,
arrived. No message is read. A phone number is the chat ``<digits>@s.whatsapp.net`` and a ``whatsapp`` address
(``<digits>@lid``) the chat of that id, each by the chat's own id or one of its others, so a group, broadcast or status
chat never counts. The list leaves out the chats the owner hid and gives a send-only chat
no time; the host checks both again by the owner's privacy rules.
"""
from __future__ import annotations

from datetime import datetime, timezone

from qorqut.extension_contacts import ContactTime
from qorqut_operations.contracts import DomainError

from . import privacy
from .operations import NOT_SET_UP
from .reader import INVALID


def read(operations, addresses, since):
    """When the newest message of each phone or ``whatsapp`` address's chat arrived, at or after ``since``.
    ``operations`` holds the installation's binding and read client."""
    wanted = {who.value.removeprefix("+") + "@s.whatsapp.net" if who.kind == "phone" else who.value: who
              for who in addresses if who.kind in ("phone", "whatsapp")}
    if not wanted:
        return []
    binding = operations.binding()
    if binding is None:
        raise DomainError("operation_unavailable", NOT_SET_UP)
    private = privacy.rule_ids(privacy.read(operations.paths.instance_root), privacy.PRIVATE_MODES)
    client = operations.reader_factory(binding["socket"])
    request = {"action": "chats", "since": int(since.timestamp()), "limit": 100}
    newest, seen = {}, set()
    while True:
        page = client.read(request)
        for chat in page.get("chats", []):
            ids = {chat["id"], *chat.get("aliases", [])}
            if chat.get("send_only") or ids & private or not chat.get("last_message_at"):
                continue
            at = datetime.fromtimestamp(chat["last_message_at"], timezone.utc)
            for chat_id in ids & wanted.keys():
                newest[wanted[chat_id]] = max(at, newest.get(wanted[chat_id], at))
        cursor = page.get("next_after")
        if not cursor:
            return [ContactTime(who, at) for who, at in newest.items()]
        if cursor in seen:
            raise DomainError("external_result_invalid", INVALID)
        seen.add(cursor)
        request = {**request, "after_chat": cursor}
