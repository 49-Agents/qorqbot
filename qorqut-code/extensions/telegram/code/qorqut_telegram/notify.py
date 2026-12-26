import re
from urllib.parse import urlsplit

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError, canonical_hash
from . import store
from .outbox import enqueue_edit, enqueue_text

BACKLOG_LIMIT = 100
LIMITS = {"event_key": 200, "title": 120, "text": 3500, "reason": 500, "link": 500}
REQUIRED = ("event_key", "title", "text", "reason")
EVENT_KEY = "^[A-Za-z0-9][A-Za-z0-9._:/@#=+-]{0,199}$"
# The host's instruction index names this file as the source of these texts.
INPUT_SCHEMA = {
    "event_key": {"type": "string", "pattern": EVENT_KEY, "maxLength": LIMITS["event_key"],
                  "description": instruction_text('notify-stable-identifier-of-the-condition-the-same-key')},
    "title": {"type": "string", "minLength": 1, "maxLength": LIMITS["title"]},
    "text": {"type": "string", "minLength": 1, "maxLength": LIMITS["text"],
             "description": instruction_text('notify-what-happened-the-impact-and-the-action-needed')},
    "reason": {"type": "string", "minLength": 1, "maxLength": LIMITS["reason"],
               "description": instruction_text('notify-why-the-owner-must-know-now')},
    "link": {"type": "string", "maxLength": LIMITS["link"],
             "description": instruction_text('notify-optional-credential-free-http-s-link')},
    "state": {"enum": ["firing", "resolved"]},
}
SUPERSEDED = ("cancelled", "superseded", "A newer update of this event replaced it before it was sent")


def _invalid(message):
    return DomainError("validation_error", message)


def clean_link(link):
    if link is None:
        return None
    if type(link) is not str or len(link) > LIMITS["link"] or any(ord(char) < 33 or ord(char) == 127 for char in link):
        raise _invalid("The link must be a short URL without spaces or control characters")
    parts = urlsplit(link)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise _invalid("The link must be a credential-free HTTP(S) URL")
    return link


def render(args, state):
    text = (f"{'URGENT' if state == 'firing' else 'RESOLVED'}: {args['title'].strip()}\n\n{args['text'].strip()}\n\n"
            f"Why now: {args['reason'].strip()}")
    if args.get("link"):
        text += f"\nDetails: {args['link']}"
    if not store.fits(text):
        raise _invalid("The notification is too long for one Telegram message; shorten the text")
    return text


def validate(args):
    """``(the content fields, state)``."""
    if not isinstance(args, dict):
        raise _invalid("A notification needs event_key, title, text and reason")
    for name in REQUIRED:
        if type(args.get(name)) is not str or not args[name].strip():
            raise _invalid(f"{name} must be non-empty text")
        if len(args[name]) > LIMITS[name]:
            raise _invalid(f"{name} is longer than {LIMITS[name]} characters")
    if not re.fullmatch(EVENT_KEY, args["event_key"]):
        raise _invalid("event_key must be a short identifier of letters, digits and ._:/@#=+-")
    state = args.get("state", "firing")
    if state not in ("firing", "resolved"):
        raise _invalid("state must be firing or resolved")
    return {**{name: args[name] for name in REQUIRED}, "link": clean_link(args.get("link"))}, state


def admit(uow, row):
    """Content that a newer transition replaced is never sent, also after an owner's retry."""
    if row["event_sequence"] is None:
        return None
    event = uow.repository("telegram_events").get((row["event_producer"], row["event_key"]))
    newer = event and event["message_id"] == row["message_id"] and event["occurrences"] > row["event_sequence"]
    return SUPERSEDED if newer else None


def notify(bridge, uow, producer, args, *, gateway_producer=None):
    """``producer`` is the caller's namespace: ``owner``, ``principal:<id>`` or ``gateway:<id>``. ``gateway_producer`` lets a
    revoked credential cancel its queued sends."""
    config = bridge.config
    if not config.enabled:
        raise DomainError("operation_unavailable", "The Telegram bridge is not enabled")
    bridge.check_binding(uow)
    content, state = validate(args)
    text = render(content, state)
    now, chat, events = bridge.now(), config.chat("urgent"), uow.repository("telegram_events")
    event_key = content["event_key"]
    values = {"state": state, "content_hash": canonical_hash({**content, "state": state}), "last_changed_at": now}
    first = {"producer_id": producer, "event_key": event_key, "first_seen_at": now, "created_at": now, "updated_at": now}
    row = events.get((producer, event_key))
    if row and (row["state"], row["content_hash"]) == (state, values["content_hash"]):
        last = store.outbox(uow, row["last_outbox_id"]) if row["last_outbox_id"] else None
        # A post that failed or was cancelled never reached the owner, so its repeat is posted again.
        if last is None or last["state"] not in ("failed", "cancelled"):
            return {"action": "suppressed", "message_id": row["message_id"], "state": state}
    if row is None and state == "resolved":
        events.insert({**first, **values})
        return {"action": "ignored", "message_id": None, "state": state}
    if store.pending_notify_count(uow, gateway_producer) >= BACKLOG_LIMIT:
        raise DomainError("busy", "The urgent notification backlog is full; retry after Telegram delivery recovers", retryable=True)
    sequence = row["occurrences"] + 1 if row else 1
    source = {"source_kind": "notify", "source_key": f"{canonical_hash([producer, event_key])[:32]}:{sequence}",
              "producer_id": gateway_producer, "event": (producer, event_key, sequence)}
    known = store.message(uow, row["message_id"]) if row and row["message_id"] else None
    update = bool(known) and row["state"] != "resolved" and store.in_destination(known, chat)
    if update:
        for older in store.query(uow, "SELECT * FROM telegram_outbox WHERE state='queued' AND source_kind='notify' AND message_id=? "
                                 "AND event_producer=? AND event_key=? AND event_sequence<?", known["id"], producer, event_key, sequence):
            store.set_outbox(uow, older, **dict(zip(("state", "error_code", "error_message"), SUPERSEDED)))
    if update and known["telegram_message_id"] is not None:
        outbox = enqueue_edit(bridge, uow, chat, known, text, **source)
    else:
        known, outbox, _ = enqueue_text(bridge, uow, chat, text=text, purpose="urgent", **source)
    values |= {"message_id": known["id"], "last_outbox_id": outbox["id"], "occurrences": sequence}
    if row is None:
        events.insert({**first, **values})
    else:
        events.update((producer, event_key), values, expected_revision=row["revision"])
    bridge.wake()
    return {"action": "updated" if update else "posted", "message_id": known["id"], "state": state}
