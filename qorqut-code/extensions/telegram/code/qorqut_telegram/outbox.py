from contextlib import ExitStack, contextmanager
import logging
import re

from qorqut_operations.contracts import DomainError
from . import store
from .api import TelegramApiError, validate_upload

LOGGER = logging.getLogger(__name__)
DELETE_LIMIT_SECONDS = 48 * 3600
BATCH = 20
JOBS = "telegram_cleanup_jobs"
TOO_OLD = {"state": "failed", "error_code": "too_old_48h",
           "error_message": "Telegram allows deleting a message only within 48 hours; delete it manually"}


class AuthorityMoved(Exception):
    """A media loader found the send's authority gone before any request. The send is queued again for the next admission to judge,
    after the backoff with ``retry``; then ``fail`` is raised."""

    def __init__(self, code, message="", *, retry=False, fail=None):
        super().__init__(message or code)
        self.code, self.retry, self.fail = code, retry, fail


def _enqueue(bridge, uow, chat, message, payload, generation=None, **entry):
    return store.enqueue(uow, chat, store.generation(uow) if generation is None else generation, bridge.config.binding_fingerprint(),
                         payload=payload, message_id=message["id"], **entry)


def _enqueue_message(bridge, uow, chat, payload, *, body, purpose, reply_to, agent_id, request=None, sensitive=False, **entry):
    bridge.check_binding(uow)
    now, reply_to = bridge.now(), reply_to or {}
    row = store.insert_message(uow, direction="outbound", chat=chat, purpose=purpose, body=body, now=now, agent_id=agent_id,
                               reply_to_id=reply_to.get("id"), reply_to_telegram_id=reply_to.get("telegram_message_id"),
                               request=request, sensitive=sensitive)
    outbox, created = _enqueue(bridge, uow, chat, row, payload, now=now, agent_id=agent_id, **entry)
    return store.message(uow, row["id"]), outbox, created


def _repeated(uow, source_kind, source_key, part="main"):
    outbox = store.outbox_by_source(uow, source_kind, source_key, part)
    return outbox and (store.message(uow, outbox["message_id"]), outbox, False)


def enqueue_text(bridge, uow, chat, *, text, purpose, source_kind, source_key, part="main", agent_id=None,
                 reply_to=None, request=None, producer_id=None, sensitive=False, next_attempt_at=None, event=None,
                 reply_markup=None, silent=False):
    """``(message, entry, created)``, once per (source_kind, source_key, part). ``silent`` sends without a notification sound."""
    known = _repeated(uow, source_kind, source_key, part)
    if known:
        return known
    if not isinstance(text, str) or not text.strip():
        raise DomainError("validation_error", "A Telegram message needs text")
    if not store.fits(text):
        raise DomainError("validation_error", "Telegram text exceeds 4000 characters or 4096 UTF-16 units")
    payload = {"text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if silent:
        payload["silent"] = True
    return _enqueue_message(bridge, uow, chat, payload, body=text, purpose=purpose, reply_to=reply_to, agent_id=agent_id,
                            request=request, sensitive=sensitive, source_kind=source_kind, source_key=source_key, part=part,
                            producer_id=producer_id, next_attempt_at=next_attempt_at, event=event)


def enqueue_file(bridge, uow, chat, *, caption, purpose, send_as, payload_id, agent_id, reply_to=None):
    """Once per payload, which the caller attaches in the same write unit."""
    return _repeated(uow, store.AGENT_FILE_SOURCE, payload_id) or _enqueue_message(
        bridge, uow, chat, {"version": 1, "payload_id": payload_id}, body=caption, purpose=purpose, reply_to=reply_to,
        agent_id=agent_id, kind=send_as, source_kind=store.AGENT_FILE_SOURCE, source_key=payload_id)


def _enqueue_change(bridge, uow, chat, target, payload, **entry):
    bridge.check_binding(uow)
    if not store.in_destination(target, chat):
        raise DomainError("binding_changed", "The message to update is not at the currently configured destination")
    return _enqueue(bridge, uow, chat, target, {**payload, "target_message_id": target["id"]}, kind="edit",
                    now=bridge.now(), agent_id=target["agent_id"], **entry)[0]


def enqueue_edit(bridge, uow, chat, target, text, *, source_kind, source_key, producer_id=None, generation=None, event=None):
    known = store.outbox_by_source(uow, source_kind, source_key)
    if known:
        return known
    if not isinstance(text, str) or not text.strip() or not store.fits(text):
        raise DomainError("validation_error", "A Telegram message needs 1-4000 characters and at most 4096 UTF-16 units")
    return _enqueue_change(bridge, uow, chat, target, {"text": text}, source_kind=source_kind, source_key=source_key,
                           producer_id=producer_id, generation=generation, event=event)


def enqueue_markup(bridge, uow, chat, target, *, source_kind, source_key, generation=None):
    """Queues the removal of the inline keyboard."""
    return store.outbox_by_source(uow, source_kind, source_key) or _enqueue_change(
        bridge, uow, chat, target, {"clear_markup": True}, source_kind=source_kind, source_key=source_key, generation=generation)


def enqueue_notice(bridge, uow, chat_name, text, source_key):
    return enqueue_text(bridge, uow, bridge.config.chat(chat_name), text=text[:store.MAX_UNICODE_CHARS], purpose="notice",
                        source_kind="notice", source_key=source_key)


def _unsupported(message, code="media_unsupported"):
    return TelegramApiError("refused", message, error_code=400, local_code=code)


class Unrecorded:
    """What a provider call did, while no write unit is admitted. It is committed as soon as one is; a crash before that leaves
    the row as claimed, which recovery settles."""

    def __init__(self):
        self._waiting = []

    def record(self, commit, *args):
        try:
            commit(*args)
        except DomainError as exc:
            if exc.code not in store.HELD:
                raise
            self._waiting.append((commit, args))

    def flush(self):
        worked = False
        while self._waiting:
            commit, args = self._waiting[0]
            try:
                commit(*args)
            except DomainError as exc:
                if exc.code not in store.HELD:
                    raise
                break
            del self._waiting[0]
            worked = True
        return worked


class Dispatcher:
    """Intent is committed before a send and the receipt after it; an uncertain result is never sent again from here."""

    def __init__(self, bridge):
        self.bridge = bridge
        self._unrecorded = Unrecorded()

    def run(self):
        worked = self.flush()
        worked = self.expire_requests() or worked
        # At most one upload, after everything else: large files never starve the other sends.
        for _ in range(BATCH):
            if store.stopping(self.bridge) or not self.dispatch_one(uploads=False):
                break
            worked = True
        return bool(not store.stopping(self.bridge) and self.dispatch_one(uploads=True)) or worked

    def _finish(self, uow, row, state, code, message=None):
        store.set_outbox(uow, row, state=state, error_code=code, error_message=(message or "")[:500] or None)
        prompt = store.message(uow, row["message_id"]) if state != "uncertain" and row["message_id"] else None
        if prompt and prompt["request_state"] == "pending":
            # A prompt the owner never got must not hold its request key or keep the chat waiting for a secret.
            store.close_request(uow, prompt, "cancelled", self.bridge.now())

    def _admit(self, uow, row, now, binding):
        """The send as a dict, or ``(state, code, message)`` that closes the row."""
        config = self.bridge.config
        if (row["config_generation"], row["binding_fingerprint"]) != (binding["generation"], binding["fingerprint"]):
            return "failed", "binding_changed", "The bot, owner or chat/agent binding changed after this was queued"
        chat = config.destination(row["chat_id"], row["message_thread_id"], row["chat_name"])
        if chat is None:
            return "failed", "destination_changed", "The saved Telegram destination is no longer the configured one"
        producer = row["producer_id"]
        if producer and not producer.startswith("principal:") and not (config.gateway.enabled and config.producer(producer)):
            return "cancelled", "producer_revoked", "The producer credential is disabled or revoked"
        hook = self.bridge.admit_hooks.get(row["source_kind"])
        verdict = hook(uow, row) if hook else None
        if verdict is not None:
            return verdict
        send = {**{key: row[key] for key in ("id", "kind", "source_kind", "chat_id", "message_thread_id", "chat_name")},
                "payload": row["payload_json"], "binding": binding}
        message = (store.message(uow, row["message_id"]) if row["message_id"] else None) or {}
        if message.get("purpose") == "blocking_input" and (
                message["request_state"] != "pending" or (message["request_expires_at"] or "9") <= now):
            return "cancelled", "request_ended", "The input request ended before it was sent"
        if message.get("reply_to_id"):
            parent = store.message(uow, message["reply_to_id"])
            if parent and not store.at_destination(parent, chat, shared=config.is_shared(chat)):
                return "failed", "reply_destination_mismatch", "The message replied to is at another destination"
            send["reply_to"] = parent and parent["telegram_message_id"]
        if row["kind"] == "edit":
            target = store.message(uow, row["payload_json"]["target_message_id"])
            if target is None or target["telegram_message_id"] is None:
                return "failed", "target_unknown", "The message to update has no known Telegram message"
            if not store.in_destination(target, chat):
                return "failed", "target_destination_mismatch", "The message to update is at another destination"
            send["provider_id"] = target["telegram_message_id"]
        return send

    def dispatch_one(self, *, uploads=None):
        """``uploads`` False skips agent files and True takes only those."""
        bridge = self.bridge
        bridge.current_config()
        now, send = bridge.now(), None

        def due(uow):
            bridge.check_binding(uow)
            return store.due_outbox(uow, now, limit=1, uploads=uploads)
        if uploads:
            with bridge.read() as uow:
                if not store.due_outbox(uow, now, limit=1, uploads=True):
                    return False
        elif not bridge.has_work(due):
            return False
        with bridge.write("dispatch.claim") as uow:
            binding = bridge.check_binding(uow)
            for row in store.due_outbox(uow, now, limit=BATCH, uploads=uploads):
                verdict = self._admit(uow, row, now, binding)
                if isinstance(verdict, dict):
                    send = verdict
                    store.set_outbox(uow, row, state="dispatching", attempts=row["attempts"] + 1, dispatch_started_at=now, next_attempt_at=None)
                    break
                self._finish(uow, row, *verdict)
        if send is None:
            return False
        # The claim is committed and no transaction is open: look at the identity once more before the effect.
        try:
            with bridge.read() as uow:
                bridge.verify_frozen(uow, binding)
        except DomainError as exc:
            self._unrecorded.record(self._requeue, send, exc.code)
            raise
        # A crash from here on leaves the row dispatching, which recovery turns into uncertain.
        try:
            if bridge.config.destination(send["chat_id"], send["message_thread_id"], send["chat_name"]) is None:
                raise TelegramApiError("refused", "The saved Telegram destination is no longer the configured one",
                                       local_code="destination_changed")
            provider_id = self._confirmed(send, self._send(send))
        except AuthorityMoved as moved:
            self._unrecorded.record(self._requeue, send, moved.code, moved.retry)
            if moved.fail is not None:
                raise moved.fail from None
        except TelegramApiError as exc:
            self._unrecorded.record(self._failure, send, exc)
        else:
            self._unrecorded.record(self._record, send, provider_id, bridge.now())
        return True

    @contextmanager
    def _claimed(self, operation, send):
        """Yields None for a row that is no longer dispatching."""
        with self.bridge.write("dispatch." + operation) as uow:
            row = store.outbox(uow, send["id"])
            yield uow, row if row and row["state"] == "dispatching" else None

    def _requeue(self, send, code, retry=False):
        with self._claimed("requeue", send) as (uow, row):
            if row:
                delay = store.plus(self.bridge.now(), self.bridge.backoff(row["attempts"])) if retry else None
                store.set_outbox(uow, row, state="queued", error_code=code, next_attempt_at=delay)

    def _send(self, send):
        api, chat_id, payload, kind = self.bridge.api, send["chat_id"], send["payload"], send["kind"]
        if send["source_kind"] == store.AGENT_FILE_SOURCE:
            if kind not in ("document", "photo"):
                raise _unsupported("An agent attachment must be a document or a photo")
            return self._send_agent_file(send)
        if kind == "text":
            options = {"disable_notification": True} if payload.get("silent") else {}
            if send["message_thread_id"] is not None:
                options["message_thread_id"] = send["message_thread_id"]
            return api.send_message(chat_id, payload["text"], send.get("reply_to"), reply_markup=payload.get("reply_markup"), **options)
        if kind != "edit":
            raise _unsupported("This outbox kind has no sender for this source")
        provider_id = send["provider_id"]
        if payload.get("clear_markup"):
            api.edit_message_reply_markup(chat_id, provider_id, {"inline_keyboard": []})
        else:
            try:
                api.edit_message_text(chat_id, provider_id, payload["text"])
            except TelegramApiError as exc:
                if exc.kind != "refused" or "not modified" not in exc.description.lower():
                    raise
        return {"message_id": provider_id}

    def _send_agent_file(self, send):
        """The loader is a context manager factory that yields ``(filename, stream, size, caption, content_type)``."""
        envelope, mode = send["payload"], send["kind"]
        if (not isinstance(envelope, dict) or set(envelope) != {"version", "payload_id"} or type(envelope["version"]) is not int
                or envelope["version"] != 1 or not isinstance(envelope["payload_id"], str)
                or not re.fullmatch("[A-Za-z0-9._:-]{1,128}", envelope["payload_id"])):
            raise _unsupported("The queued attachment is not a version 1 payload reference")
        loader = self.bridge.media_loaders.get(store.AGENT_FILE_SOURCE)
        if loader is None:
            raise _unsupported("No attachment loader is registered")
        stack = ExitStack()
        try:
            try:
                media = stack.enter_context(loader(envelope))
            except (DomainError, OSError) as exc:
                reason = f"is unavailable ({exc.code})" if isinstance(exc, DomainError) else "could not be read"
                raise _unsupported(f"The sealed attachment {reason}", "media_unavailable") from None
            if not isinstance(media, tuple) or len(media) != 5:
                raise _unsupported("The attachment loader returned an unexpected shape", "media_invalid")
            filename, stream, size, caption, content_type = media
            caption, content_type = validate_upload(mode, filename, size, caption, content_type)
            upload = getattr(self.bridge.api, f"send_{mode}_stream")
            return upload(send["chat_id"], filename, stream, size, caption, message_thread_id=send["message_thread_id"],
                          reply_to_message_id=send.get("reply_to"), content_type=content_type)
        finally:
            try:
                stack.close()
            except Exception:
                LOGGER.exception("Closing a Telegram attachment source failed")

    @staticmethod
    def _confirmed(send, result):
        """A topic send whose answer does not name that chat and topic may have landed elsewhere."""
        answer = result if isinstance(result, dict) else {}
        provider_id, thread, chat = answer.get("message_id"), send["message_thread_id"], answer.get("chat")
        if type(provider_id) is not int or provider_id <= 0:
            raise TelegramApiError("uncertain", "The provider returned no message identifier")
        if thread is not None and send["kind"] != "edit" and not (
                isinstance(chat, dict) and (chat.get("id"), answer.get("message_thread_id")) == (send["chat_id"], thread)
                and answer.get("is_topic_message", True) is True):
            raise TelegramApiError("uncertain", "The provider's response did not confirm the intended chat and topic")
        return provider_id

    def flush(self):
        return self._unrecorded.flush()

    def _record(self, send, provider_id, now):
        with self._claimed("receipt", send) as (uow, row):
            if row is None:
                return
            row = store.set_outbox(uow, row, state="sent", provider_message_id=provider_id, sent_at=now, error_code=None, error_message=None)
            changes = {"telegram_message_id": provider_id}
            if send["kind"] == "edit":
                changes = {"body": send["payload"]["text"]} if "text" in send["payload"] else {}
            if row["message_id"] and changes:
                store.update_message(uow, store.message(uow, row["message_id"]), **changes)
            hook = self.bridge.sent_hooks.get(row["source_kind"])
            if hook:
                hook(uow, row, provider_id)

    def _failure(self, send, exc):
        bridge = self.bridge
        now = bridge.now()
        with self._claimed("failure", send) as (uow, row):
            if row is None:
                return
            if exc.uncertain:
                self._finish(uow, row, "uncertain", "provider_" + exc.kind, exc.description)
            elif exc.kind == "refused":
                code = exc.local_code or ("target_missing" if exc.message_missing else f"refused_{exc.error_code or 'unknown'}")
                self._finish(uow, row, "failed", code, exc.description)
            elif row["attempts"] >= bridge.timings["max_attempts"]:
                self._finish(uow, row, "failed", exc.kind + "_exhausted", exc.description)
            else:
                delay = exc.retry_after + bridge.rng.random() if exc.kind == "rate_limited" else bridge.backoff(row["attempts"])
                store.set_outbox(uow, row, state="queued", next_attempt_at=store.plus(now, delay), error_code=exc.kind,
                                 error_message=exc.description[:500])

    def expire_requests(self):
        bridge = self.bridge
        now = bridge.now()

        def expired(uow):
            return store.query(uow, "SELECT * FROM telegram_messages WHERE request_state='pending' AND direction='outbound' "
                               "AND request_expires_at<=?", now)
        if not bridge.has_work(expired):
            return False
        with bridge.write("requests.expire") as uow:
            rows = expired(uow)
            for row in rows:
                store.close_request(uow, row, "expired", row["request_expires_at"])
                outbox = store.outbox(uow, row["outbox_id"]) if row["outbox_id"] else None
                if outbox and outbox["state"] == "queued":
                    self._finish(uow, outbox, "cancelled", "request_ended", "The input request expired before it was sent")
                if row["input_mode"] == "secret":
                    store.enqueue_cleanup(uow, row["id"], "secret_request_expired", now=now)
        return bool(rows)


class Cleanup:
    def __init__(self, bridge):
        self.bridge = bridge
        self._unrecorded = Unrecorded()

    def run(self):
        worked, done = self._unrecorded.flush(), 0
        while done < BATCH and self.one():
            done += 1
        return worked or done > 0

    def _verdict(self, uow, job, message, now):
        """The changes that settle or postpone a job, or None when its message can be deleted now."""
        outbox = (store.outbox(uow, message["outbox_id"]) if message["outbox_id"] else None) or {}
        sent_at = message["direction"] == "outbound" and outbox.get("sent_at") or message["occurred_at"]
        too_old = store.plus(sent_at, DELETE_LIMIT_SECONDS) <= now
        if message["telegram_message_id"] is not None:
            if self.bridge.config.destination(message["chat_id"], message["message_thread_id"], message["chat_name"]) is None:
                return {"state": "failed", "error_code": "unknown_chat"}
            return TOO_OLD if too_old else None
        if outbox.get("state", "failed") in ("failed", "cancelled"):
            return {"state": "deleted", "completed_at": now, "error_code": "never_sent"}
        if outbox["state"] == "uncertain":
            return {"state": "failed", "error_code": store.CLEANUP_SEND_UNCERTAIN,
                    "error_message": "The send is uncertain; nothing is known to delete until it is resolved"}
        if too_old:
            return TOO_OLD
        # Wait for the send. The backoff grows with the time waited: ``attempts`` counts delete requests only.
        since = max(job["created_at"], outbox["resolved_at"] or job["created_at"])
        waited = max(0.0, (store.parse(now) - store.parse(since)).total_seconds())
        steps = int(waited / self.bridge.timings["backoff_base"]).bit_length() + 1
        return {"next_attempt_at": store.plus(now, self.bridge.backoff(steps))}

    def one(self):
        """Returns whether a delete request was made."""
        bridge = self.bridge
        bridge.current_config()
        now, target = bridge.now(), None

        def due(uow):
            bridge.check_binding(uow)
            return store.query(uow, f"SELECT * FROM {JOBS} WHERE state='queued' AND (next_attempt_at IS NULL OR next_attempt_at<=?) "
                               "AND (not_before IS NULL OR not_before<=?) ORDER BY created_at, rowid LIMIT ?", now, now, BATCH)
        if not bridge.has_work(due):
            return False
        with bridge.write("cleanup.claim") as uow:
            for job in due(uow):
                message = store.message(uow, job["message_id"])
                verdict = self._verdict(uow, job, message, now)
                if verdict is None:
                    target = message["chat_id"], message["telegram_message_id"]
                    verdict = {"state": "deleting", "attempts": job["attempts"] + 1}
                store.change(uow, JOBS, job, **verdict)
                if target:
                    break
        if target is None:
            return False
        state, code = "deleted", None
        try:
            bridge.api.delete_message(*target)
        except TelegramApiError as exc:
            if exc.message_missing:
                code = "already_gone"
            elif exc.kind == "refused":
                state, code = "failed", TOO_OLD["error_code"] if exc.too_old else f"delete_refused_{exc.error_code or 'unknown'}"
            else:
                state, code = "queued", exc.kind
        self._unrecorded.record(self._record_delete, job["id"], state, code)
        return True

    def _record_delete(self, job_id, state, code):
        bridge = self.bridge
        now = bridge.now()
        with bridge.write("cleanup.receipt") as uow:
            job = uow.repository(JOBS).get(job_id)
            if job is None or job["state"] != "deleting":
                return
            changes = {"completed_at": now} if state == "deleted" else {}
            if state == "queued":
                if job["attempts"] >= bridge.timings["cleanup_attempts"]:
                    state, code = "failed", code + "_exhausted"
                else:
                    changes["next_attempt_at"] = store.plus(now, bridge.backoff(job["attempts"]))
            store.change(uow, JOBS, job, state=state, error_code=code, **changes)
