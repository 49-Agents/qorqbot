from datetime import datetime, timezone
import re

from qorqut.outbound_files.validation import FILENAME_MAX_BYTES
from .store import iso

ATTACHMENTS = ("photo", "document", "video", "audio", "voice", "video_note", "sticker", "animation", "contact", "location", "venue",
               "poll", "dice", "game", "story", "paid_media", "checklist")
SERVICE = {"new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo", "delete_chat_photo", "group_chat_created",
           "supergroup_chat_created", "channel_chat_created", "migrate_to_chat_id", "migrate_from_chat_id", "pinned_message",
           "message_auto_delete_timer_changed", "forum_topic_created", "forum_topic_edited", "forum_topic_closed",
           "forum_topic_reopened", "general_forum_topic_hidden", "general_forum_topic_unhidden", "video_chat_started",
           "video_chat_ended", "video_chat_participants_invited", "boost_added", "chat_background_set", "write_access_allowed",
           "users_shared", "chat_shared", "giveaway_created", "giveaway_completed"}
FORWARDED = {"forward_origin", "forward_from", "forward_from_chat", "forward_date"}
IGNORED = ("edited_message", "channel_post", "edited_channel_post", "business_connection", "business_message",
           "edited_business_message", "deleted_business_messages", "message_reaction_count", "inline_query", "chosen_inline_result",
           "shipping_query", "pre_checkout_query", "poll", "poll_answer", "my_chat_member", "chat_member",
           "chat_join_request", "chat_boost", "removed_chat_boost")
MIME = re.compile(r"[a-z0-9!#$%&'*+.^_`|~-]+/[a-z0-9!#$%&'*+.^_`|~-]+")


def _typed(source, key, kind):
    """A boolean is no integer."""
    value = source.get(key) if source else None
    return value if type(value) is kind else None


def _sent_at(source):
    seconds = _typed(source, "date", int)
    return None if seconds is None or seconds < 0 else iso(datetime.fromtimestamp(seconds, timezone.utc))


def _topic(message):
    """``(thread_id, invalid)``; malformed metadata is never read as a whole chat."""
    thread, marked = _typed(message, "message_thread_id", int), message.get("is_topic_message", False)
    if type(marked) is not bool or "message_thread_id" in message and (thread is None or thread <= 0) or marked and thread is None:
        return None, True
    return thread if marked else None, False


def _place(source, author, author_key, message):
    """``author_key`` marks a sender that hides behind a chat."""
    chat, user = _typed(message, "chat", dict), _typed(source, author, dict)
    return {"chat_id": _typed(chat, "id", int), "chat_type": chat.get("type") if chat else None,
            "message_id": _typed(message, "message_id", int), "actor_id": _typed(user, "id", int),
            "from_is_bot": bool(user and user.get("is_bot")), "anonymous": user is None or author_key in source}


def _descriptor(kind, value):
    if not isinstance(value, dict) or not (_typed(value, "file_id", str) and _typed(value, "file_unique_id", str)):
        return None
    result = {"kind": kind, "file_id": value["file_id"], "file_unique_id": value["file_unique_id"]}
    for key in ("file_size", *{"voice": ("duration",), "audio": ("duration",), "photo": ("width", "height")}.get(kind, ())):
        number = _typed(value, key, int)
        if number is not None and number >= 0:
            result[key] = number
    mime = (_typed(value, "mime_type", str) or "").lower()
    if kind == "photo":
        result["mime_type"] = "image/jpeg"
    elif MIME.fullmatch(mime):
        result["mime_type"] = mime
    elif kind == "voice":
        result["mime_type"] = "audio/ogg"
    if kind in ("audio", "document") and _typed(value, "file_name", str) is not None:
        result["file_name"] = value["file_name"].encode("utf-8", "replace")[:FILENAME_MAX_BYTES].decode("utf-8", "ignore")
    return result


def _media(message):
    found = []
    for kind in ("photo", "document", "audio", "voice"):
        value = message.get(kind)
        # A photo comes in several sizes; the last of the largest is used.
        sizes = value if kind == "photo" and isinstance(value, list) else [] if kind == "photo" else [value]
        known = [item for item in (_descriptor(kind, size) for size in sizes) if item]
        found += sorted(known, key=lambda item: item.get("width", 0) * item.get("height", 0))[-1:]
    return found


def _message(message):
    thread, invalid = _topic(message)
    reply = _typed(message, "reply_to_message", dict)
    target = _typed(reply, "message_id", int)
    # Telegram shows a plain topic message as a reply to the message that created the topic, whose id is the thread's.
    if target is None or "forum_topic_created" in reply or target == thread:
        target = None
    text = _typed(message, "text", str)
    return {**_place(message, "from", "sender_chat", message), "kind": "message", "sent_at": _sent_at(message),
            "service": not SERVICE.isdisjoint(message), "forwarded": not FORWARDED.isdisjoint(message),
            "message_thread_id": thread, "topic_invalid": invalid,
            "text": _typed(message, "caption", str) if text is None else text,
            "attachments": [key for key in ATTACHMENTS if key in message], "media": _media(message),
            "reply": None if target is None else {"message_id": target}}


def _reaction(reaction):
    def emoji(key):
        return [item["emoji"] if isinstance(item, dict) and item.get("type") == "emoji" and isinstance(item.get("emoji"), str)
                else "other" for item in _typed(reaction, key, list) or []]
    return {**_place(reaction, "user", "actor_chat", reaction), "kind": "message_reaction", "sent_at": _sent_at(reaction),
            "old": emoji("old_reaction"), "new": emoji("new_reaction")}


def _callback(query):
    message = _typed(query, "message", dict) or {}
    thread, invalid = _topic(message)
    return {**_place(query, "from", "sender_chat", message), "kind": "callback_query", "message_thread_id": thread,
            "topic_invalid": invalid, "callback_query_id": _typed(query, "id", str) or None, "data": _typed(query, "data", str)}


def normalize_update(raw):
    update_id = _typed(raw, "update_id", int) if isinstance(raw, dict) else None
    if update_id is None or update_id < 0:
        return None
    ignored = {"update_id": update_id, "kind": "ignored"}
    for key, reduce in (("message", _message), ("message_reaction", _reaction), ("callback_query", _callback)):
        if key in raw:
            value = raw[key]
            if isinstance(value, dict) and (reduce is _callback or isinstance(value.get("chat"), dict)):
                result = reduce(value)
                if reduce is _callback or None not in (result["chat_id"], result["message_id"]):
                    return {"update_id": update_id, **result}
            return {**ignored, "reason": "malformed"}
    return {**ignored, "reason": next((key for key in IGNORED if key in raw), "unsupported_update_type")}
