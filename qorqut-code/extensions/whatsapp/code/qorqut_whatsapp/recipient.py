from __future__ import annotations

import re
from datetime import datetime, timezone

from qorqut.signoffs.recipients import NOT_READ, UNREADABLE, excerpt

from . import privacy

SHOWN = 2
_PHONE = re.compile(r"(\d{7,15})@(?:s\.whatsapp\.net|c\.us)")


def _instant(seconds) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def recipient_facts(client, chat_id, instance) -> list:
    try:
        rules = privacy.read(instance)

        def read(action, **request):
            return privacy.filter_read(action, client.read({"action": action, **request}), rules)

        def latest(action, limit):
            # One person can have two chat ids.
            return [message for identity in ids for message in read(action, chat_id=identity, limit=limit)["messages"]]

        chat = next(item for item in read("chats", query=chat_id)["chats"] if item["id"] == chat_id)
        ids, facts, group = [chat_id, *chat["aliases"]], [], chat["is_group"]
        if not group:
            phone = next(filter(None, map(_PHONE.fullmatch, ids)), None)
            facts.append(("Number", "+" + phone[1] if phone else "Not known"))
        if chat.get("send_only") or privacy.rule_ids(rules, privacy.PRIVATE_MODES).intersection(ids):
            return [*facts, ("Earlier messages", "Not shown: this chat is set to send only")]
        found = sorted(latest("messages", SHOWN), key=lambda message: message["sent_at"])[-SHOWN:]
        if not found:
            return [*facts, ("Earlier messages", "None known: this chat was never used from here")]
        if not any(message["from_me"] for message in found):
            sent = [message["sent_at"] for message in latest("sent", 1)]
            facts.append(("You last wrote here", "", _instant(max(sent))) if sent
                         else ("You wrote here", "Never, as far as known"))
        for message in found:
            writer = ("You wrote" if message["from_me"]
                      else f"{message.get('sender_name') or 'Someone'} wrote" if group else "They wrote")
            words = excerpt(message["text"]) or f"({message['kind' if message['state'] == 'active' else 'state']})"
            facts.append((writer, words, _instant(message["sent_at"])))
        return facts
    except (*UNREADABLE, StopIteration):
        return [("Earlier messages", NOT_READ)]
