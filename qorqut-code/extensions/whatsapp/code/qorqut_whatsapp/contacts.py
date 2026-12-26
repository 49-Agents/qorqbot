from __future__ import annotations

from datetime import datetime, timezone

from qorqut.extension_contacts import ContactTime
from qorqut_operations.contracts import DomainError

from . import privacy
from .operations import NOT_SET_UP
from .reader import chat_pages


def read(operations, addresses, since):
    wanted = {who.value.removeprefix("+") + "@s.whatsapp.net" if who.kind == "phone" else who.value: who
              for who in addresses if who.kind in ("phone", "whatsapp")}
    if not wanted:
        return []
    binding = operations.binding()
    if binding is None:
        raise DomainError("operation_unavailable", NOT_SET_UP)
    private = privacy.rule_ids(privacy.read(operations.paths.instance_root), privacy.PRIVATE_MODES)
    request = {"action": "chats", "since": int(since.timestamp()), "limit": 100}
    newest = {}
    for page in chat_pages(operations.reader_factory(binding["socket"]), request):
        for chat in page.get("chats", []):
            ids = {chat["id"], *chat.get("aliases", [])}
            if chat.get("send_only") or ids & private or not chat.get("last_message_at"):
                continue
            at = datetime.fromtimestamp(chat["last_message_at"], timezone.utc)
            for chat_id in ids & wanted.keys():
                newest[wanted[chat_id]] = max(at, newest.get(wanted[chat_id], at))
    return [ContactTime(who, at) for who, at in newest.items()]
