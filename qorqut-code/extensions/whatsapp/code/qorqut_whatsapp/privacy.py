from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from qorqut.private_files import read_private_file
from qorqut_operations.contracts import DomainError

from . import binding
from .reader import ReadClient

_list = list  # `list` and `set` are this module's owner actions

NAME = "privacy.json"
VERSION = 1
VISIBLE, SEND_ONLY, HIDDEN = "visible", "send_only", "hidden"
MODES = (VISIBLE, SEND_ONLY, HIDDEN)
PRIVATE_MODES = (HIDDEN, SEND_ONLY)
ID_LIMIT = 256
PAGE_LIMIT = 50
MAX_BYTES = 256 * 1024
# Fixed texts: a refusal must never quote a chat id or name.
INVALID = "The WhatsApp chat privacy rules file is invalid"
NOT_FOUND = "chat_id is not in the owner's WhatsApp chat list"
INVALID_QUERY = "invalid query or page cursor"
INVALID_MODE = "mode must be visible, send_only or hidden"
INVALID_ID = "chat_id is one exact id from the WhatsApp chat list"
_LOCK = threading.Lock()


def path(instance: Path) -> Path:
    return binding.private_path(instance) / NAME


def _invalid() -> DomainError:
    return DomainError("invalid_configuration", INVALID)


def _rule_ok(rule) -> bool:
    return (isinstance(rule, dict) and rule.keys() == {"chat_id", "aliases", "mode", "name"}
            and isinstance(rule["chat_id"], str) and bool(rule["chat_id"]) and isinstance(rule["aliases"], _list)
            and all(isinstance(alias, str) and alias for alias in rule["aliases"])
            and rule["mode"] in PRIVATE_MODES and isinstance(rule["name"], str))


def _validated(value) -> list:
    if (isinstance(value, dict) and value.keys() == {"version", "chats"} and type(value["version"]) is int
            and value["version"] == VERSION and isinstance(value["chats"], _list)
            and all(map(_rule_ok, value["chats"]))):
        return value["chats"]
    raise _invalid()


def read(instance: Path) -> list:
    target = path(instance)
    try:
        os.lstat(target)
    except FileNotFoundError:
        return []
    except OSError:
        raise _invalid() from None
    try:
        return [dict(rule) for rule in _validated(json.loads(read_private_file(target, max_bytes=MAX_BYTES)))]
    except (DomainError, ValueError):
        raise _invalid() from None


def write(instance: Path, rules) -> None:
    value = {"version": VERSION, "chats": [dict(rule) for rule in rules]}
    _validated(value)
    binding.replace_private(instance, NAME, binding.json_file(value))


def rule_ids(rules, modes) -> set:
    return {identity for rule in rules if rule["mode"] in modes for identity in (rule["chat_id"], *rule["aliases"])}


def filter_read(action, result, rules) -> dict:
    if not rules or not isinstance(result, dict):
        return result
    key = {"chats": "chats", "messages": "messages", "sent": "messages", "changes": "changes"}.get(action)
    if key is None or not isinstance(result.get(key), _list):
        return result
    silent = rule_ids(rules, PRIVATE_MODES)
    rows = result[key]
    if action == "chats":
        hidden = rule_ids(rules, (HIDDEN,))
        kept = [chat for chat in rows if not (isinstance(chat, dict) and chat.get("id") in hidden)]
    elif action == "changes":
        kept = [change for change in rows
                if not (isinstance(change, dict) and isinstance(change.get("message"), dict)
                        and change["message"].get("chat_id") in silent)]
    else:
        kept = [{**message, "copies": [copy for copy in message["copies"] if copy.get("chat_id") not in silent]}
                if isinstance(message, dict) and isinstance(message.get("copies"), _list) else message
                for message in rows if not (isinstance(message, dict) and message.get("chat_id") in silent)]
    return {**result, key: kept}


def _binding(instance):
    try:
        return binding.load_binding(instance)
    except DomainError:
        return None


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _aliases(value) -> list:
    return [alias for alias in value if isinstance(alias, str) and alias] if isinstance(value, _list) else []


def _chat(value, chat_id):
    if value is None:
        return None
    try:
        chats = ReadClient(value["socket"]).read({"action": "chats", "query": chat_id}).get("chats")
    except DomainError:
        return None
    if isinstance(chats, _list):
        return next((chat for chat in chats if isinstance(chat, dict) and chat.get("id") == chat_id), None)
    return None


def list(paths, query="", after_chat="") -> dict:
    if not isinstance(query, str) or not isinstance(after_chat, str):
        raise DomainError("validation_error", INVALID_QUERY)
    instance = paths.instance_root
    rules = [{key: rule[key] for key in ("chat_id", "name", "mode")} for rule in read(instance)]
    value = _binding(instance)
    chats, next_after, connected = [], "", False
    if value is not None:
        try:
            answer = ReadClient(value["socket"]).read(
                {"action": "chats", "query": query, "after_chat": after_chat, "limit": PAGE_LIMIT})
        except DomainError as problem:
            if problem.code != "operation_unavailable":
                raise
            answer = None
        if isinstance(answer, dict) and isinstance(answer.get("chats"), _list):
            connected, next_after = True, _text(answer.get("next_after"))
            chats = [{"id": chat["id"], "name": _text(chat.get("name")), "aliases": _aliases(chat.get("aliases")),
                      "mode": SEND_ONLY if chat.get("send_only") is True else VISIBLE}
                     for chat in answer["chats"]
                     if isinstance(chat, dict) and isinstance(chat.get("id"), str) and chat["id"]]
    return {"chats": chats, "next_after": next_after, "rules": rules, "connected": connected}


def set(paths, receiver, chat_id, mode) -> dict:
    if mode not in MODES:
        raise DomainError("validation_error", INVALID_MODE)
    if not isinstance(chat_id, str) or not 1 <= len(chat_id) <= ID_LIMIT:
        raise DomainError("validation_error", INVALID_ID)
    with _LOCK:
        instance = paths.instance_root
        rules = read(instance)
        existing = next((rule for rule in rules if chat_id == rule["chat_id"] or chat_id in rule["aliases"]), None)
        value = _binding(instance)
        chat = _chat(value, chat_id)
        if existing is None and chat is None:
            raise DomainError("not_found", NOT_FOUND)
        kept = [rule for rule in rules if rule is not existing]
        covered = None
        if mode != VISIBLE:
            stored = existing["chat_id"] if existing else chat_id
            if chat is None:
                name, aliases = existing["name"], [alias for alias in existing["aliases"] if alias != stored]
            else:
                name = _text(chat.get("name"))
                aliases = sorted({*_aliases(chat.get("aliases"))} - {stored})
            covered = {stored, *aliases}
            kept = [rule for rule in kept if covered.isdisjoint((rule["chat_id"], *rule["aliases"]))]
            kept.append({"chat_id": stored, "aliases": aliases, "mode": mode, "name": name})
        write(instance, kept)
        if receiver is not None:
            receiver.reload()
        if covered and value is not None:
            from .media import Downloads
            Downloads(paths).purge(value["agent_id"], covered)
    return list(paths)
