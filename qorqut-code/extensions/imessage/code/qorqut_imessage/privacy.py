from __future__ import annotations

import threading

from qorqut_operations.contracts import DomainError
from qorqut_whatsapp.media import Downloads
from qorqut_whatsapp.privacy import ID_LIMIT, INVALID_MODE, INVALID_QUERY, MODES, PAGE_LIMIT, SEND_ONLY, VISIBLE

from . import ID, store

_SET = threading.Lock()


def listing(operations, query="", after_chat="") -> dict:
    """One page of chats and every rule; the rules also when Messages cannot be read."""
    if not isinstance(query, str) or not isinstance(after_chat, str):
        raise DomainError("validation_error", INVALID_QUERY)
    rules = [{key: rule[key] for key in ("chat_id", "name", "mode")} for rule in store.rules(operations.root)]
    answer = {"chats": [], "next_after": "", "connected": False, "rules": rules}
    try:
        page = operations.messages().read({"action": "chats", "query": query, "after_chat": after_chat, "limit": PAGE_LIMIT})
    except DomainError as problem:
        if problem.code != "operation_unavailable":
            raise
        return answer
    chats = [{"id": chat["id"], "name": chat["name"], "aliases": [], "mode": SEND_ONLY if chat.get("send_only") else VISIBLE}
             for chat in page["chats"]]
    return {**answer, "chats": chats, "next_after": page.get("next_after", ""), "connected": True}


def change(operations, chat_id, mode) -> dict:
    """Stores one chat's mode, removes files opened from a chat now private, and answers the new listing."""
    if mode not in MODES:
        raise DomainError("validation_error", INVALID_MODE)
    if not isinstance(chat_id, str) or not 1 <= len(chat_id) <= ID_LIMIT:
        raise DomainError("validation_error", "chat_id is one exact id from the iMessage chat list")
    with _SET:
        rules = store.rules(operations.root)
        name = next((rule["name"] for rule in rules if rule["chat_id"] == chat_id), None)
        if name is None:
            chat = operations.messages().chat(chat_id)
            if chat is None:
                raise DomainError("not_found", "chat_id is not in the owner's iMessage chat list")
            name = chat["name"]
        kept = [rule for rule in rules if rule["chat_id"] != chat_id]
        if mode != VISIBLE:
            kept.append({"chat_id": chat_id, "aliases": [], "mode": mode, "name": name})
        store.save_rules(operations.root, kept)
        record = store.load(operations.root)
        if mode != VISIBLE and record is not None:
            Downloads(operations.paths, ID).purge(record["agent_id"], {chat_id})
    return listing(operations)
