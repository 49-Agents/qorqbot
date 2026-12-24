"""What a WhatsApp send card shows beside the message: the recipient's number, whether this chat was ever used from here, and
the last messages in it. The same private chats stay private as in every read: the card is a record agents can open."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from qorqut.signoffs.recipients import NOT_READ, UNREADABLE, excerpt

from . import privacy

SHOWN = 2
_PHONE = re.compile(r"(\d{7,15})@(?:s\.whatsapp\.net|c\.us)")


def recipient_facts(client, chat_id, instance) -> list:
    """The facts of one chat (``qorqut.signoffs.recipients``) from the connector's index, which starts when the phone was
    linked. One person can have two chat ids, so the messages of every id the connector knows for the chat are read."""
    try:
        rules = privacy.read(instance)

        def read(action, **request):
            return privacy.filter_read(action, client.read({"action": action, **request}), rules)

        chat = next(item for item in read("chats", query=chat_id)["chats"] if item["id"] == chat_id)
        ids, facts = [chat_id, *chat["aliases"]], []
        if not chat["is_group"]:
            phone = next(filter(None, map(_PHONE.fullmatch, ids)), None)
            facts.append(("Number", "+" + phone[1] if phone else "Not known"))
        if chat.get("send_only") or privacy.rule_ids(rules, privacy.PRIVATE_MODES).intersection(ids):
            return [*facts, ("Earlier messages", "Not shown: this chat is set to send only")]
        found = sorted((message for identity in ids for message in read("messages", chat_id=identity, limit=SHOWN)["messages"]),
                       key=lambda message: message["sent_at"])[-SHOWN:]
        if not found:
            return [*facts, ("Earlier messages", "None known: this chat was never used from here")]
        if not any(message["from_me"] for message in found):
            sent = [message["sent_at"] for identity in ids for message in read("sent", chat_id=identity, limit=1)["messages"]]
            facts.append(("You last wrote here", "", _instant(max(sent))) if sent else ("You wrote here", "Never, as far as known"))
        return facts + [(_writer(message, chat["is_group"]), _words(message), _instant(message["sent_at"])) for message in found]
    except (*UNREADABLE, StopIteration):
        return [("Earlier messages", NOT_READ)]


def _writer(message, group) -> str:
    if message["from_me"]:
        return "You wrote"
    return f"{message.get('sender_name') or 'Someone'} wrote" if group else "They wrote"


def _words(message) -> str:
    return excerpt(message["text"]) or f"({message['kind'] if message['state'] == 'active' else message['state']})"


def _instant(seconds) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")
