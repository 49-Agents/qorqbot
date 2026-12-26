import logging

from qorqut_operations.contracts import DomainError, new_id
from . import store
from .api import TelegramApiError
from .config import AGENT_CHATS
from .inbound_media import document_name, is_audio
from .inbox_port import MAX_BODY, deliver_owner_message
from .outbox import enqueue_notice

LOGGER = logging.getLogger(__name__)
LABELS = {"ordubashy": "Ordubashy", "signoffs": "Signoffs", "urgent": "Urgent Notifications"}
SECRET_LIFETIME_SECONDS = 600
EXCERPT = 300
MAX_UPDATE_ATTEMPTS = 3
ONLY_OWNER_TOAST = "Only the owner can decide this."
NOT_CURRENT = "This card is not current."
OUT_OF_DATE = "This card is out of date. Open the Signoffs view."
MEDIA_NOTES = {
    "too_large": "Telegram lets bots download files of at most 20 MB.",
    "download_failed": "Telegram did not send the file.",
    "not_saved": "the file could not be written to your downloads.",
    "not_connected": "OpenRouter is not connected (Settings, Connections).",
    "unsupported": "this kind of audio is not supported.",
    "failed": "OpenRouter did not return text.",
}
NOTICE_REASONS = {
    "too_large": "a file over 20 MB",
    "download_failed": "a file Telegram did not send",
    "not_saved": "a file that could not be saved",
    **dict.fromkeys(("not_connected", "unsupported", "failed"), "audio that was not transcribed"),
    "transcript_cut": "a transcript too long to pass on in full",
}
UNSUPPORTED_NOTICE = ("Only photos, files, voice notes and audio are passed on. Other attachments (video, stickers, "
                      "locations and the like) are not; only the text was passed on.")
_ENDED = "That secret request has expired or was already answered, so nothing was delivered. Ask the agent to request it again."
REFUSALS = {
    "too_long": "That message is longer than 16000 characters, so it was not delivered. Send a shorter one.",
    "control_characters": "That message contains terminal control characters, so it was not delivered. Send plain text.",
    "empty": "That message had no text to deliver.",
    "expired": _ENDED,
    "request_ended": _ENDED,
    "cross_topic_reply": "That reply points at a message from another topic, so it was not delivered. Reply inside this topic.",
    "secret_needs_text": "Voice notes, photos and files are not used to answer a secret request. Please type it.",
}


def clean_text(text):
    """``(text, error)``, one of them None."""
    if len(text) > 16000:
        return None, "too_long"
    text = text.replace("\r\n", "\n")
    if any(store.is_control(char) and char not in "\n\t" for char in text):
        return None, "control_characters"
    return (text, None) if text.strip() else (None, "empty")


def attachment_marker(kinds):
    return f"[Telegram attachment not delivered: {', '.join(kinds)}]"


def _duration(seconds):
    if type(seconds) is not int:
        return ""
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f" {hours}:{minutes:02d}:{seconds:02d}" if hours else f" {minutes}:{seconds:02d}"


def _media_line(descriptor):
    kind, note, audio = descriptor["kind"], descriptor.get("note"), is_audio(descriptor)
    reason = MEDIA_NOTES.get(note)
    label = {"voice": "Voice note", "photo": "Photo"}.get(kind, "Audio file" if audio else "File")
    if note in ("too_large", "download_failed", "not_saved"):
        name = f" ({document_name(descriptor['file_name'])})" if descriptor.get("file_name") else ""
        return f"[{label} {'not saved' if note == 'not_saved' else 'not downloaded'}{name}: {reason}]"
    transcribed = "transcribed automatically. It may contain mistakes.]"
    if kind == "voice":
        label += _duration(descriptor.get("duration"))
        return f"[{label} not transcribed: {reason}]" if note else f"[{label}, {transcribed}"
    saved = f"[{label} saved: {descriptor.get('saved_path', '')}"
    if kind == "photo":
        return f"{saved}. Open it with Read.]"
    size = descriptor.get("size", 0) / 1024
    size = f"{size / 1024:.1f} MB" if size >= 1024 else f"{size:.1f} KB"
    saved += f" ({descriptor.get('mime_type') or 'application/octet-stream'}, {size})"
    if not audio:
        return f"{saved}. Open it with Read.]"
    return f"{saved}. Not transcribed: {reason}]" if note else f"{saved}, {transcribed}"


def _shorten(text, limit, mark):
    """``limit`` holds at least the mark."""
    kept = text[:max(0, limit - len(mark) - 1)]
    return f"{kept}\n{mark}" if kept else mark


def media_text(caption, descriptors, unsupported, limit):
    """At most ``limit`` characters. A transcript that is cut and was not saved gets the note ``transcript_cut``."""
    lines = [_media_line(descriptor) for descriptor in descriptors]
    if unsupported:
        lines.append(attachment_marker(unsupported))
    fixed = "\n".join(lines)

    def cut(text, mark="[Message cut here.]"):
        room = limit - len(mark) - 1
        return f"{text[:room]}\n{mark}" if room >= 0 else mark[:max(0, limit)]
    if len(fixed) > limit:
        return cut(fixed)
    if caption:
        room = limit - len(fixed) - bool(lines)
        if len(caption) > room:
            mark = "[Caption cut here.]"
            if room < len(mark):
                return cut(f"{caption}\n{fixed}")
            caption = _shorten(caption, room, mark)
        lines.insert(0, caption)
    left = limit - len("\n".join(lines))
    for index, descriptor in enumerate(descriptors, 1 if caption else 0):
        text = descriptor.get("transcript")
        if not isinstance(text, str) or not text:
            continue
        if len(text) >= left:
            path = descriptor.get("transcript_path")
            mark = f"[Transcript cut here. The full text is in {path}.]" if path else "[Transcript cut here. The rest could not be saved.]"
            if not path:
                descriptor["note"] = "transcript_cut"
            if left <= len(mark):
                continue
            text = _shorten(text, left - 1, mark)
        lines[index] += "\n" + text
        left -= len(text) + 1
    return "\n".join(lines)


def _ignored(reason, toast=None):
    return "ignored", reason, toast and {"toast": toast}


class Inbound:
    def __init__(self, bridge):
        self.bridge = bridge

    def prepare(self, items):
        """Runs before the batch is stored: takes out every text that will not be routed or would be refused, and spools secrets."""
        bridge = self.bridge
        now = bridge.now()
        secrets = []
        answered = {}  # secret request id -> when the text of this batch that answers it was sent
        with bridge.read() as uow:
            binding = bridge.check_binding(uow)
            if store.get_state(uow) is None:
                raise DomainError("operation_unavailable", "The Telegram bridge has not been activated")
            for item in items:
                item["binding"] = binding
                if item.get("kind") != "message":
                    continue
                chat, reason = self.message_route(uow, item)
                if reason or chat.name not in AGENT_CHATS and chat.name != "signoffs":
                    item.pop("text", None)
                    continue
                text, attachments = item.get("text"), item.get("attachments")
                has_text = isinstance(text, str)
                governing = (self.governing_secret(uow, chat, item, now, answered)
                             if chat.name in AGENT_CHATS and (attachments or has_text) else None)
                if governing:
                    prompt, deliverable = governing
                    item.pop("text", None)
                    item.update(sensitive=True, request_message_id=prompt["id"])
                    if attachments:
                        item.pop("media", None)
                        item["refused"] = "secret_needs_text"
                        continue
                    text, error = clean_text(text) if deliverable else (None, "expired")
                    if error:
                        item["refused"] = error
                    else:
                        answered.setdefault(prompt["id"], item["sent_at"])
                        expiry = store.iso(store.parse(prompt["request_expires_at"]))
                        secrets.append((item, text, min(expiry, store.plus(now, SECRET_LIFETIME_SECONDS))))
                elif has_text and text and (error := clean_text(text)[1]):
                    item["refused"] = error
                    del item["text"]
                    item.pop("media", None)
        # A crash between here and the commit leaves an orphan file, which the sweep at startup removes.
        for item, text, expiry in secrets:
            item.update(spool_id=bridge.spool.put(text, expiry), spool_expires_at=expiry)
        return items

    def crosses_destination(self, uow, chat, item):
        parent = self.reply_parent(uow, chat, item)
        return parent is not None and not store.at_destination(parent, chat, shared=self.bridge.config.is_shared(chat))

    @staticmethod
    def reply_parent(uow, chat, item):
        reply = (item.get("reply") or {}).get("message_id")
        return store.message_by_provider(uow, chat.chat_id, reply) if reply else None

    def governing_secret(self, uow, chat, item, now, answered=None):
        """``(prompt, still deliverable)`` when this message is sensitive: it replies to a secret prompt or was sent while one was
        open."""
        prompt = self.reply_parent(uow, chat, item)
        if not store.in_destination(prompt, chat) or prompt["input_mode"] != "secret":
            prompt = store.secret_at(uow, chat, item["sent_at"])
            if prompt is None or item["sent_at"] > (answered or {}).get(prompt["id"], item["sent_at"]):
                return None
        return prompt, prompt["request_state"] == "pending" and prompt["request_expires_at"] > now

    def process_pending(self):
        worked = False
        while True:
            with self.bridge.read() as uow:
                state = store.get_state(uow)
                rows = store.pending_updates(uow, state["bot_id"], 50) if state else []
            if not rows:
                return worked
            for row in rows:
                self.process(row)
            worked = True

    def process(self, row):
        bridge, item, key = self.bridge, row["normalized"], (row["bot_id"], row["update_id"])
        try:
            with bridge.write("inbound") as uow:
                current = uow.repository("telegram_updates").get(key)
                if current is None or current["state"] != "received":
                    return
                now = bridge.now()
                state, reason, result = self._route(uow, item, now)
                store.finish_update(uow, *key, state, reason=reason, result=result, now=now)
            finished, toast = True, (result or {}).get("toast")
        except DomainError as exc:
            if exc.code in store.HELD or exc.code in store.FAIL_CLOSED:
                raise
            LOGGER.warning("Telegram update %s failed: %s", row["update_id"], exc.code)
            finished, toast = self._record_failure(row, exc.code), NOT_CURRENT
        # A press is answered once, after its outcome is committed, so that a later attempt cannot contradict the answer.
        if finished and item.get("kind") == "callback_query":
            self._answer(item, toast)
        bridge.wake()

    def _answer(self, item, toast):
        query = item.get("callback_query_id")
        answer = getattr(getattr(self.bridge, "api", None), "answer_callback_query", None)
        if not isinstance(query, str) or not query or answer is None:
            return
        try:
            answer(query, toast)
        except TelegramApiError as exc:
            LOGGER.warning("A Telegram button press was not answered (%s)", exc.error_code or exc.kind)

    def _record_failure(self, row, code):
        """Returns whether it was the last attempt."""
        key = row["bot_id"], row["update_id"]
        with self.bridge.write("inbound.failure") as uow:
            updates = uow.repository("telegram_updates")
            current = updates.get(key)
            if current is None or current["state"] != "received":
                return False
            attempts = current["attempts"] + 1
            state = "failed" if attempts >= MAX_UPDATE_ATTEMPTS else "received"
            updates.update(key, {"attempts": attempts, "reason": code, "state": state}, expected_revision=current["revision"])
            return state == "failed"

    def message_route(self, uow, item):
        """``(chat, reason)``; only a cross-topic reply gives both."""
        config = self.bridge.config
        if item.get("kind") != "message":
            return None, "no_message_route"
        if item.get("binding") != self.bridge.check_binding(uow):
            return None, "binding_changed"
        if item.get("topic_invalid"):
            return None, "invalid_topic"
        chat = config.destination(item.get("chat_id"), item.get("message_thread_id"))
        if chat is None:
            return None, "unknown_topic" if config.chats_in(item.get("chat_id")) else "unknown_chat"
        reason = self._refusal(uow, chat, item)
        if reason:
            return None, reason
        return chat, "cross_topic_reply" if self.crosses_destination(uow, chat, item) else None

    def _refusal(self, uow, chat, item):
        if item.get("chat_type") != chat.chat_type:
            return "chat_type_mismatch"
        if item.get("anonymous"):
            return "anonymous_actor"
        if item.get("from_is_bot"):
            return "bot_actor"
        if item.get("actor_id") != self.bridge.config.owner_telegram_user_id:
            return "not_owner"
        if item.get("service"):
            return "service_message"
        state, sent_at = store.get_state(uow), item.get("sent_at") or ""
        if sent_at < state["activation_at"]:
            return "before_activation"
        return "before_binding_effective" if sent_at < state["binding_effective_at"] else None

    def _route(self, uow, item, now):
        """``(state, reason, result)``. An update keeps the identity it was fetched under and is discarded after a rebinding."""
        config, kind = self.bridge.config, item["kind"]
        if kind == "ignored":
            return _ignored(item.get("reason", "ignored"))
        if kind == "message":
            chat, reason = self.message_route(uow, item)
            if reason:
                if reason == "cross_topic_reply":
                    self._notice(uow, chat, item["update_id"], reason)
                return _ignored(reason)
            if chat.name in AGENT_CHATS:
                # Where one private chat carries all three names, a reply to a Signoff post is a Signoff reply.
                parent = self.reply_parent(uow, chat, item) if config.is_shared(chat) else None
                if parent is None or (parent["direction"], parent["chat_name"]) != ("outbound", "signoffs"):
                    return self._owner_message(uow, chat, item, now)
                chat = config.chat("signoffs")
            if chat.name != "signoffs":
                return _ignored("no_inbound_route")
            return self.bridge.signoff_bridge.route_reply(uow, chat, item, now)
        # A reaction or a press names no topic. The Signoff handling resolves it through the stored post.
        press = kind == "callback_query"
        if press and (item.get("anonymous") or item.get("from_is_bot") or item.get("actor_id") != config.owner_telegram_user_id):
            return _ignored("not_owner", ONLY_OWNER_TOAST)
        if item.get("binding") != self.bridge.check_binding(uow):
            return _ignored("binding_changed", OUT_OF_DATE if press else None)
        toast, bindings = NOT_CURRENT if press else None, config.chats_in(item.get("chat_id"))
        if not bindings:
            return _ignored("unknown_chat", toast)
        if press:
            reason = None if item.get("chat_type") == bindings[0].chat_type else "chat_type_mismatch"
        else:
            reason = self._refusal(uow, bindings[0], item)
        if not reason and not any(chat.name == "signoffs" for chat in bindings):
            reason = "no_callback_route" if press else "no_reaction_route"
        if reason:
            return _ignored(reason, toast)
        signoffs = self.bridge.signoff_bridge
        return (signoffs.route_callback if press else signoffs.route_reaction)(uow, item, now)

    def _notice(self, uow, chat, update_id, code, text=None):
        enqueue_notice(self.bridge, uow, chat.name, text or REFUSALS[code], f"inbound:{update_id}:{code}")

    def _owner_message(self, uow, chat, item, now):
        bridge, agent_id, update_id = self.bridge, chat.agent_id, item["update_id"]
        sensitive, refusal, spool_id = bool(item.get("sensitive")), item.get("refused"), item.get("spool_id")
        parent = self.reply_parent(uow, chat, item)
        if not store.at_destination(parent, chat, shared=bridge.config.is_shared(chat)):
            parent = None
        if sensitive:
            request = store.message(uow, item["request_message_id"])
        else:
            request = parent if parent and parent["request_key"] else store.pending_request(uow, chat)
        text, attachments, media = None, item.get("attachments") or [], item.get("media") or []
        if not refusal:
            if sensitive:
                refusal = None if request and request["request_state"] == "pending" else "request_ended"
            elif item.get("text"):
                text, refusal = clean_text(item["text"])
            elif not attachments:
                refusal = "empty"
        if not refusal:
            try:
                bridge.check_agent_chat(uow, chat)
            except DomainError:
                refusal = "agent_unavailable"
        message_id = new_id()
        header = self._header(uow, item, parent, request, sensitive, message_id)
        if attachments and not refusal and not sensitive:
            handled = {descriptor.get("kind") for descriptor in media}
            unsupported = [kind for kind in attachments if kind not in handled]
            text = media_text(text, media, unsupported, max(0, MAX_BODY - len(_fitting(header, ""))))
            reasons = list(dict.fromkeys(NOTICE_REASONS[file["note"]] for file in media if file.get("note") in NOTICE_REASONS))
            if reasons and unsupported:
                reasons.append("attachments that are not passed on (video, stickers and the like)")
            if reasons:
                self._notice(uow, chat, update_id, "attachments", "Some of your message could not be passed on in full: "
                             f"{', '.join(reasons)}. Ordubashy got the rest.")
            elif unsupported:
                self._notice(uow, chat, update_id, "attachments", UNSUPPORTED_NOTICE)
        answers = sensitive and request or parent
        store.insert_message(
            uow, direction="inbound", chat=chat, purpose="owner", body=f"[not delivered: {refusal}]" if refusal else text, now=now,
            occurred_at=item["sent_at"], agent_id=agent_id, reply_to_id=answers and answers["id"], update_id=update_id,
            reply_to_telegram_id=(item.get("reply") or {}).get("message_id"), telegram_message_id=item["message_id"],
            sensitive=sensitive, message_id=message_id)
        if refusal:
            if spool_id:
                bridge.spool.delete(spool_id)
            if sensitive:
                store.enqueue_cleanup(uow, message_id, "secret_refused", now=now)
            self._notice(uow, chat, update_id, refusal, REFUSALS.get(refusal)
                         or f"The {LABELS[chat.name]} agent is not active, so your message was not delivered.")
            return "done", "refused_" + refusal, {"delivered": False, "reason": refusal}
        if request and request["request_state"] == "pending" and (sensitive or parent and parent["id"] == request["id"]):
            store.close_request(uow, request, "answered", item["sent_at"])
        binding = item["binding"]
        correlation, event_id = deliver_owner_message(
            uow, owner_id=binding["owner"], agent_id=agent_id, body="\n".join(header) if sensitive else _fitting(header, text),
            created_at=now, summary="Secret input from the owner (redacted)" if sensitive else None)
        profile = uow.repository("agent_profiles", project_id=None).get(agent_id)
        uow.repository("telegram_owner_inputs").insert({
            "id": new_id(), "purpose": "owner_message", "state": "queued", "message_id": message_id, "correlation_id": correlation,
            "inbox_event_id": str(event_id), "agent_id": agent_id, "target_fingerprint": store.target_fingerprint(profile),
            "owner_principal_id": binding["owner"], "config_generation": binding["generation"],
            "binding_fingerprint": binding["fingerprint"], "sensitive": int(sensitive), "spool_id": spool_id,
            "expires_at": item.get("spool_expires_at"), "created_at": now, "updated_at": now})
        return "done", None, {"delivered": "queued", "correlation_id": correlation}

    @staticmethod
    def _header(uow, item, parent, request, sensitive, message_id):
        lines = [f"[Telegram message {message_id}]"]
        if parent:
            words = "(redacted)"
            if not parent["body_redacted"] and parent["body"] is not None:
                words = " ".join(store.display_text(parent["body"], store.attachment_of(uow, parent["id"])).split())
                words = words[:EXCERPT] + "…" * (len(words) > EXCERPT)
            who = "your earlier message" if parent["direction"] == "outbound" else "an earlier owner message"
            lines.append(f'[In reply to {who} {parent["id"]}: "{words}"]')
        elif item.get("reply"):
            lines.append("[In reply to a Telegram message that is not in the bridge history]")
        if request:
            lines.append(f"[Request {request['request_key']} ({request['input_mode']}): {request['request_reason']}]")
        if sensitive:
            lines.append("[Secret input: the value is not stored here. It is queued for direct delivery to the agent's session "
                         "and is discarded if it cannot be delivered before it expires.]")
        return lines


def _fitting(header, text):
    """The text is never cut: the header gives way, its first line last."""
    bodies = ("\n".join((*header, text)), f"{header[0]}\n{text}", text)
    return next((body for body in bodies if len(body) <= MAX_BODY), text)
