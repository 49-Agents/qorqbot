"""The owner's chat privacy rules: ``private/extensions/whatsapp/privacy.json``.

One rule per chat the owner marked as ``hidden`` (the chat is not in the chat list, no message, change, search hit or
file of it reaches an agent) or ``send_only`` (it is listed with its name and id and may be sent to after the owner's
Signoff, but none of its messages or files is readable). A chat with no rule is visible; there is no ``visible`` entry.

The file is versioned and validated on read and before every write. Only the owner's dashboard reads or writes it: the
extension's owner route calls ``list`` and ``set``, and no MCP tool, catalog entry, policy rule or guidance text names
the rules. The Go helper reads the same file (``--privacy-file``) and enforces it when it stores and serves; the host
keeps the checks it can make by itself: ``filter_read`` for ``whatsapp_read`` (``operations.py``), a refusal for
``whatsapp_media`` (``media.py``) and the removal of downloaded copies (``Downloads.purge``) after a chat is hidden.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import threading

from qorqut.private_files import fsync_directory, read_private_file, write_private_file
from qorqut_operations.contracts import DomainError

from . import binding
from .reader import ReadClient

# The owner actions below are named ``list`` and ``set``; keep the builtins they would shadow for the checks in them.
_list, _set = list, set

NAME = "privacy.json"
VERSION = 1
VISIBLE = "visible"
SEND_ONLY = "send_only"
HIDDEN = "hidden"
MODES = (VISIBLE, SEND_ONLY, HIDDEN)      # the owner's three choices in the panel
PRIVATE_MODES = (HIDDEN, SEND_ONLY)       # the modes whose content an agent never reads
ID_LIMIT = 256                            # the same limit as whatsapp_read and whatsapp_media
PAGE_LIMIT = 50                           # one page of the helper's chat list
MAX_BYTES = 256 * 1024
# Fixed, so a refusal can never quote a chat id or a name back into the owner's page or a log.
INVALID = "The WhatsApp chat privacy rules file is invalid"
NOT_FOUND = "chat_id is not in the owner's WhatsApp chat list"
INVALID_QUERY = "invalid query or page cursor"
INVALID_MODE = "mode must be visible, send_only or hidden"
INVALID_ID = "chat_id is one exact id from the WhatsApp chat list"
_SET = threading.Lock()


def path(instance: Path) -> Path:
    """The rule file beside the installation binding."""
    return binding.private_path(instance) / NAME


def _invalid() -> DomainError:
    return DomainError("invalid_configuration", INVALID)


def _validated(value) -> list:
    """The rules of a version 1 file, or ``INVALID``. The contract's exact shape: two top-level keys, and every rule
    with a chat id, its aliases, a stored mode and the owner's name."""
    if (not isinstance(value, dict) or _set(value) != {"version", "chats"}
            or type(value["version"]) is not int or value["version"] != VERSION
            or not isinstance(value["chats"], _list)):
        raise _invalid()
    for rule in value["chats"]:
        if (not isinstance(rule, dict) or _set(rule) != {"chat_id", "aliases", "mode", "name"}
                or not isinstance(rule["chat_id"], str) or not rule["chat_id"]
                or not isinstance(rule["aliases"], _list)
                or not all(isinstance(alias, str) and alias for alias in rule["aliases"])
                or rule["mode"] not in PRIVATE_MODES
                or not isinstance(rule["name"], str)):
            raise _invalid()
    return value["chats"]


def read(instance: Path) -> list:
    """Every rule, validated; a missing file is no rules. A symlink, a file that is not private, one over the size
    bound or content the contract does not allow is refused (``invalid_configuration``)."""
    target = path(instance)
    try:
        os.lstat(target)
    except FileNotFoundError:
        return []
    except OSError:
        raise _invalid() from None
    try:
        return [dict(rule) for rule in _validated(json.loads(read_private_file(target, max_bytes=MAX_BYTES)))]
    except (DomainError, ValueError, UnicodeError):
        raise _invalid() from None


def write(instance: Path, rules) -> None:
    """Replace the whole rule file, atomically and with mode 0600, through the private-file helpers; a rules list the
    contract would refuse is never written."""
    value = {"version": VERSION, "chats": [dict(rule) for rule in rules]}
    _validated(value)
    data = (json.dumps(value, indent=2) + "\n").encode("utf-8")
    folder = binding.make_private(instance)
    temporary = "." + NAME + "." + secrets.token_hex(6)
    write_private_file(folder, temporary, data)
    os.replace(folder / temporary, folder / NAME)
    fsync_directory(folder)


def rule_ids(rules, modes) -> set:
    """Every id the rules of those modes cover: each chat id and each alias. Ids are compared as exact strings."""
    wanted = _set(modes)
    found = _set()
    for rule in rules:
        if rule["mode"] in wanted:
            found.add(rule["chat_id"])
            found.update(rule["aliases"])
    return found


def filter_read(action, result, rules) -> dict:
    """The host's second check of one ``whatsapp_read`` answer: a hidden chat leaves the chat list, and messages and
    changes of a hidden or send-only chat are dropped. Cursors and every other field stay exactly as the helper sent
    them."""
    if not rules or not isinstance(result, dict):
        return result
    hidden = rule_ids(rules, (HIDDEN,))
    silent = rule_ids(rules, PRIVATE_MODES)
    if action == "chats" and isinstance(result.get("chats"), _list):
        return {**result, "chats": [chat for chat in result["chats"]
                                    if not (isinstance(chat, dict) and chat.get("id") in hidden)]}
    if action in ("messages", "sent") and isinstance(result.get("messages"), _list):
        return {**result, "messages": [
            {**message, "copies": [copy for copy in message["copies"] if copy.get("chat_id") not in silent]}
            if isinstance(message, dict) and isinstance(message.get("copies"), _list) else message
            for message in result["messages"]
            if not (isinstance(message, dict) and message.get("chat_id") in silent)]}
    if action == "changes" and isinstance(result.get("changes"), _list):
        return {**result, "changes": [change for change in result["changes"]
                                      if not (isinstance(change, dict) and isinstance(change.get("message"), dict)
                                              and change["message"].get("chat_id") in silent)]}
    return result


def _helper(instance):
    """The installation binding, or None when there is none or it cannot be read (the panel still owns the rules)."""
    try:
        return binding.load_binding(instance)
    except DomainError:
        return None


def _chat(value, chat_id):
    """The helper's chat object whose ``id`` is exactly ``chat_id``, or None when it is not listed or not reachable."""
    if value is None:
        return None
    try:
        answer = ReadClient(value["socket"]).read({"action": "chats", "query": chat_id})
    except DomainError:
        return None
    chats = answer.get("chats")
    if not isinstance(chats, _list):
        return None
    return next((chat for chat in chats if isinstance(chat, dict) and chat.get("id") == chat_id), None)


def _identity(rule, chat, chat_id):
    """The name and the aliases to store: the helper's current ones, or the ones the rule already holds."""
    if chat is None:
        return rule["name"], [alias for alias in rule["aliases"] if alias != chat_id]
    aliases = chat.get("aliases")
    name = chat.get("name")
    cleaned = sorted({alias for alias in aliases if isinstance(alias, str) and alias and alias != chat_id}) \
        if isinstance(aliases, _list) else []
    return (name if isinstance(name, str) else ""), cleaned


def _line(rule) -> dict:
    return {"chat_id": rule["chat_id"], "name": rule["name"], "mode": rule["mode"]}


def list(paths, query="", after_chat="") -> dict:
    """One page of the helper's chat list and the whole rule file, for the owner's panel. When the helper is not
    reachable the page is empty and ``connected`` is false; the rules are returned either way."""
    if not isinstance(query, str) or not isinstance(after_chat, str):
        raise DomainError("validation_error", INVALID_QUERY)
    instance = paths.instance_root
    rules = read(instance)
    shown = [_line(rule) for rule in rules]
    value = _helper(instance)
    chats, next_after, connected = [], "", False
    if value is not None:
        try:
            answer = ReadClient(value["socket"]).read({"action": "chats", "query": query, "after_chat": after_chat,
                                                       "limit": PAGE_LIMIT})
        except DomainError as problem:
            if problem.code != "operation_unavailable":
                raise
            answer = None
        if isinstance(answer, dict) and isinstance(answer.get("chats"), _list):
            connected = True
            next_after = answer.get("next_after") if isinstance(answer.get("next_after"), str) else ""
            for chat in answer["chats"]:
                if not isinstance(chat, dict) or not isinstance(chat.get("id"), str) or not chat["id"]:
                    continue
                aliases = chat.get("aliases")
                chats.append({"id": chat["id"],
                              "name": chat.get("name") if isinstance(chat.get("name"), str) else "",
                              "aliases": [alias for alias in aliases if isinstance(alias, str) and alias]
                                         if isinstance(aliases, _list) else [],
                              "mode": SEND_ONLY if chat.get("send_only") is True else VISIBLE})
    return {"chats": chats, "next_after": next_after, "rules": shown, "connected": connected}


def set(paths, receiver, chat_id, mode) -> dict:
    """Store one chat's mode and answer the ``list`` shape.

    A chat that is neither in the helper's chat list nor in the rules is refused (``not_found``); its name and aliases
    come from the helper's list, or from the rule that already holds it. ``visible`` removes the rule. Every change is
    written once, then the running helper reloads the file and the copies already downloaded for a hidden or send-only
    chat are removed. One owner action at a time: ``set`` is serialized with a lock."""
    if mode not in MODES:
        raise DomainError("validation_error", INVALID_MODE)
    if not isinstance(chat_id, str) or not 1 <= len(chat_id) <= ID_LIMIT:
        raise DomainError("validation_error", INVALID_ID)
    with _SET:
        instance = paths.instance_root
        rules = read(instance)
        existing = next((rule for rule in rules if rule["chat_id"] == chat_id or chat_id in rule["aliases"]), None)
        value = _helper(instance)
        chat = _chat(value, chat_id)
        if existing is None and chat is None:
            raise DomainError("not_found", NOT_FOUND)
        if mode == VISIBLE:
            kept = [rule for rule in rules if rule is not existing]
            stored = None
        else:
            stored_id = existing["chat_id"] if existing is not None else chat_id
            name, aliases = _identity(existing, chat, stored_id)
            stored = {"chat_id": stored_id, "aliases": aliases, "mode": mode, "name": name}
            covered = {stored["chat_id"], *aliases}
            kept = [rule for rule in rules if rule is not existing
                    and not ({rule["chat_id"], *rule["aliases"]} & covered)]
            kept.append(stored)
        write(instance, kept)
        if receiver is not None:
            receiver.reload()
        if stored is not None and value is not None:
            from .media import Downloads
            Downloads(paths).purge(value["agent_id"], {stored["chat_id"], *stored["aliases"]})
    return list(paths)