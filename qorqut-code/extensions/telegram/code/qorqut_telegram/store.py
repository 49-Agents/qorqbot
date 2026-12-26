from datetime import datetime, timedelta, timezone
import json
import unicodedata

from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain
from qorqut_operations.storage.repositories import decode_row as decode

# The pinned identity is refused: every effect stops until the operator reconfigures. The first two are never repaired automatically.
MISMATCH_CODES = ("owner_binding_mismatch", "installation_binding_mismatch")
FAIL_CLOSED = (*MISMATCH_CODES, "binding_changed", "binding_invalid")
HELD = ("maintenance", "busy")  # a write unit was refused for now; the same work is accepted later
OPEN_STATES = "('queued','dispatching','uncertain')"
HISTORY_PURPOSES = ("reply", "blocking_input", "update", "owner")
REDACTED_BODY = "[secret input redacted]"
AGENT_FILE_SOURCE = "agent_file"
PAYLOAD_TABLE = "telegram_file_payloads"
MAX_UNICODE_CHARS = 4000
MAX_UTF16_UNITS = 4096
# The cleanup of a message whose send is uncertain stops with this code until the owner resolves the send.
CLEANUP_SEND_UNCERTAIN = "send_uncertain"
_AT = "chat_name=? AND chat_id=? AND message_thread_id IS ?"


def iso(value):
    """Fixed width, so that stored times compare as text."""
    if value.tzinfo is None:
        raise ValueError("Telegram clocks must return aware timestamps")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def plus(now, seconds):
    return iso(parse(now) + timedelta(seconds=seconds))


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def fits(text):
    return len(text) <= MAX_UNICODE_CHARS and utf16_units(text) <= MAX_UTF16_UNITS


def is_control(char):
    return unicodedata.category(char) == "Cc"


def splits_line(text):
    return any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in text)


def stopping(bridge):
    stop = getattr(bridge, "_stop", None)
    return stop is not None and stop.is_set()


def target_fingerprint(profile):
    data = profile["profile_json"]
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        data = {}
    return canonical_hash({"agent": profile["agent_id"], "home": None, "namespace": "ecosystem", "runtime": data.get("runtime"),
                           "workspace": profile["workspace"], "role": (data.get("role") or {}).get("id")})


def query(uow, sql, *args):
    return [dict(row) for row in uow.connection.execute(sql, args).fetchall()]


def first(uow, sql, *args):
    row = uow.connection.execute(sql, args).fetchone()
    return dict(row) if row else None


def scalar(uow, sql, *args):
    return uow.connection.execute(sql, args).fetchone()[0]


def change(uow, table, row, **changes):
    return uow.repository(table).update(row["id"], changes, expected_revision=row["revision"])


def active_principal(uow, principal_id, kind="human"):
    row = uow.repository("principals").get(principal_id)
    return row if row and row["active"] and row["kind"] == kind else None


def principal_or_none(uow, principal_id):
    """These tables have no foreign key to principals, so a stale identity is recorded as none."""
    return principal_id if principal_id is not None and uow.repository("principals").get(principal_id) else None


def get_state(uow):
    return uow.repository("telegram_state").get("telegram")


def touch_state(uow, **changes):
    state = get_state(uow)
    return state and change(uow, "telegram_state", state, **changes)


def generation(uow):
    return (get_state(uow) or {}).get("config_generation", 1)


def ensure_state(uow, config, installation, *, now):
    """Only an edited configuration that names the actual owner repins the row, as a new generation."""
    state, here = get_state(uow), installation["installation_id"]
    pin = {"binding_fingerprint": config.binding_fingerprint(), "owner_principal_id": config.owner_principal_id,
           "owner_telegram_user_id": config.owner_telegram_user_id}
    if not active_principal(uow, config.owner_principal_id):
        raise DomainError("binding_invalid", "The bound Qorqut owner is missing or inactive")
    if here != config.installation_id or state and here != state["installation_id"]:
        raise DomainError("installation_binding_mismatch",
                          "The configured or saved installation is not this installation; this state cannot be reused for it")
    if state and state["bot_id"] != config.bot_id:
        raise DomainError("binding_conflict", "The saved Telegram state belongs to a different bot; its cursor cannot be reused")
    if installation["owner_principal_id"] != config.owner_principal_id:
        raise DomainError("owner_binding_mismatch", "The installation owner is not the configured Qorqut owner; edit "
                          "expected_owner_principal_id to repin" if state else "The configured Qorqut owner is not the installation owner")
    if state is None:
        return uow.repository("telegram_state").insert({
            "id": "telegram", "bot_id": config.bot_id, "installation_id": here, **pin, "config_generation": 1, "poll_offset": 0,
            "binding_effective_at": config.activation_at, "activation_at": config.activation_at, "created_at": now, "updated_at": now})
    if (pin["binding_fingerprint"], pin["owner_telegram_user_id"]) == (state["binding_fingerprint"], state["owner_telegram_user_id"]):
        return state
    # Telegram dates have second precision: only the next whole second is surely after this change.
    effective = iso(parse(now).replace(microsecond=0) + timedelta(seconds=1))
    state = change(uow, "telegram_state", state, **pin, config_generation=state["config_generation"] + 1,
                   binding_effective_at=max(effective, state["binding_effective_at"]))
    # A request asked at a place that its chat name no longer means can never be answered and would block a new one.
    for chat in config.chats:
        for row in query(uow, "SELECT * FROM telegram_messages WHERE request_state='pending' AND chat_name=? "
                         "AND NOT (chat_id=? AND message_thread_id IS ?)", *_place(chat).values()):
            close_request(uow, row, "cancelled", now)
    return state


def store_batch(uow, bot_id, updates, *, now, polled_at):
    """A duplicate keeps its first row. Returns the number of new ones."""
    state = get_state(uow)
    if state is None or state["bot_id"] != bot_id:
        raise DomainError("binding_conflict", "Telegram state does not match the polling bot")
    new = sum(uow.connection.execute(
        "INSERT OR IGNORE INTO telegram_updates(state,received_at,created_at,updated_at,bot_id,normalized_json,update_id,kind,"
        "chat_id,message_id,actor_id,sent_at) VALUES('received',?,?,?,?,?,?,?,?,?,?,?)",
        (now, now, now, bot_id, json.dumps(plain(item), sort_keys=True), item["update_id"], item["kind"],
         *map(item.get, ("chat_id", "message_id", "actor_id", "sent_at")))).rowcount for item in updates)
    changes = {"last_update_received_at": now} if updates else {}
    touch_state(uow, last_poll_at=polled_at, **changes,
                poll_offset=max([state["poll_offset"], *(item["update_id"] + 1 for item in updates)]))
    return new


def pending_updates(uow, bot_id, limit):
    return [row | {"normalized": json.loads(row["normalized_json"])} for row in query(
        uow, "SELECT * FROM telegram_updates WHERE bot_id=? AND state='received' ORDER BY update_id LIMIT ?", bot_id, limit)]


def finish_update(uow, bot_id, update_id, state, *, reason=None, result=None, now):
    updates = uow.repository("telegram_updates")
    row = updates.get((bot_id, update_id), required=True)
    values = {"state": state, "reason": reason, "attempts": row["attempts"] + 1,
              "processed_at": now if state in ("done", "ignored") else None}
    if result is not None:
        values["result_json"] = result
    # An ignored update keeps its metadata, never the words. An unchanged JSON text is not rewritten.
    kept = {key: value for key, value in row["normalized_json"].items() if key not in ("text", "attachments", "media")}
    if state == "ignored" and kept != row["normalized_json"]:
        values["normalized_json"] = kept
    return updates.update((bot_id, update_id), values, expected_revision=row["revision"])


def _place(chat):
    return {"chat_name": chat.name, "chat_id": chat.chat_id, "message_thread_id": chat.message_thread_id}


def in_destination(row, chat):
    return in_place(row, chat) and row["chat_name"] == chat.name


def in_place(row, chat):
    """Whatever the logical name."""
    return bool(row) and (row["chat_id"], row["message_thread_id"]) == (chat.chat_id, chat.message_thread_id)


def at_destination(row, chat, *, shared=False):
    """With ``shared`` (one private chat carries all three names) any name at that place counts."""
    return in_place(row, chat) and (shared or row["chat_name"] == chat.name)


def message(uow, message_id):
    return uow.repository("telegram_messages").get(message_id)


def message_by_provider(uow, chat_id, provider_message_id):
    """Provider ids are unique in a chat, not in a topic: compare the destination before routing by it."""
    return first(uow, "SELECT * FROM telegram_messages WHERE chat_id=? AND telegram_message_id=?", chat_id, provider_message_id)


def insert_message(uow, *, direction, chat, purpose, body, now, occurred_at=None, agent_id=None, reply_to_id=None,
                   reply_to_telegram_id=None, request=None, update_id=None, outbox_id=None, telegram_message_id=None,
                   sensitive=False, message_id=None):
    hidden = 1 if sensitive else 0
    asked = {"request_key": request["request_key"], "input_mode": request["input_mode"], "request_state": "pending",
             "request_reason": request.get("reason"), "request_expires_at": request["expires_at"]} if request else {}
    return uow.repository("telegram_messages").insert({
        "id": message_id or new_id(), **_place(chat), **asked, "direction": direction, "purpose": purpose,
        "body": None if sensitive else body, "body_redacted": hidden, "sensitive": hidden, "agent_id": principal_or_none(uow, agent_id),
        "reply_to_id": reply_to_id, "reply_to_telegram_id": reply_to_telegram_id, "telegram_message_id": telegram_message_id,
        "update_id": update_id, "outbox_id": outbox_id, "occurred_at": occurred_at or now, "created_at": now, "updated_at": now})


def update_message(uow, row, **changes):
    return change(uow, "telegram_messages", row, **changes)


def close_request(uow, row, state, closed_at):
    return update_message(uow, row, request_state=state, request_closed_at=closed_at)


def attachment_view(row):
    return {name: row[name] for name in ("filename", "send_as", "size", "sha256")}


def attachment_of(uow, message_id):
    return first(uow, f"SELECT filename, send_as, size_bytes AS size, sha256 FROM {PAYLOAD_TABLE} "
                 "WHERE message_id=? AND sha256 IS NOT NULL", message_id)


def display_text(body, attachment):
    if attachment is None or (body or "").strip():
        return body
    return f"{'Photo' if attachment['send_as'] == 'photo' else 'File'}: {attachment['filename']}"


def pending_request(uow, chat, request_key=None):
    return first(uow, f"SELECT * FROM telegram_messages WHERE {_AT} AND request_state='pending' AND request_key=ifnull(?,request_key) "
                 "ORDER BY occurred_at DESC LIMIT 1", *_place(chat).values(), request_key)


def secret_at(uow, chat, sent_at):
    """The newest secret request that was open when a text was sent. A Telegram date names a whole second, so both ends count as
    open."""
    return first(uow, f"SELECT * FROM telegram_messages WHERE {_AT} AND direction='outbound' AND input_mode='secret' "
                 "AND substr(occurred_at,1,19)<=substr(?,1,19) AND request_expires_at>=? AND (request_closed_at IS NULL OR request_closed_at>=?) "
                 "ORDER BY occurred_at DESC, rowid DESC LIMIT 1", *_place(chat).values(), sent_at, sent_at, sent_at)


def history(uow, chat, agent_id, *, activation_at, limit):
    at = " AND ".join("m." + part for part in _AT.split(" AND "))
    return query(
        uow, "SELECT m.*, o.state AS delivery_state, o.id AS delivery_id, p.filename, p.send_as, p.size_bytes AS size, p.sha256 "
        f"FROM telegram_messages m LEFT JOIN telegram_outbox o ON o.id=m.outbox_id LEFT JOIN {PAYLOAD_TABLE} p ON p.message_id=m.id "
        f"WHERE {at} AND m.agent_id=? AND m.occurred_at>=? AND m.purpose IN {HISTORY_PURPOSES} "
        "AND (m.direction='inbound' OR o.state IS NOT 'cancelled') ORDER BY m.occurred_at DESC, m.rowid DESC LIMIT ?",
        *_place(chat).values(), agent_id, activation_at, limit)[::-1]


def outbox(uow, outbox_id):
    return uow.repository("telegram_outbox").get(outbox_id)


def set_outbox(uow, row, **changes):
    return change(uow, "telegram_outbox", row, **changes)


def outbox_by_source(uow, source_kind, source_key, part="main"):
    return decode(first(uow, "SELECT * FROM telegram_outbox WHERE source_kind=? AND source_key=? AND part=?",
                        source_kind, source_key, part))


def enqueue(uow, chat, config_generation, binding_fingerprint, *, kind="text", source_kind, source_key, part="main",
            payload, now, message_id=None, agent_id=None, producer_id=None, next_attempt_at=None, event=None):
    """``(row, created)``; a known (source_kind, source_key, part) is returned unchanged. ``event`` is ``(producer, event_key,
    sequence)``."""
    existing = outbox_by_source(uow, source_kind, source_key, part)
    if existing is not None:
        return existing, False
    row = uow.repository("telegram_outbox").insert({
        "id": new_id(), **_place(chat), "kind": kind, "source_kind": source_kind, "source_key": source_key, "part": part,
        "message_id": message_id, "payload_json": payload, "state": "queued", "next_attempt_at": next_attempt_at,
        "config_generation": config_generation, "binding_fingerprint": binding_fingerprint, "producer_id": producer_id,
        "agent_id": principal_or_none(uow, agent_id), **dict(zip(("event_producer", "event_key", "event_sequence"), event or ())),
        "created_at": now, "updated_at": now})
    sent = message(uow, message_id) if message_id is not None else None
    if sent and sent["outbox_id"] is None:
        update_message(uow, sent, outbox_id=row["id"])
    return row, True


def refuse_uncertain_repeat(uow, chat, *, body, reply_to_id=None, sha256=None):
    if sha256 is None:
        source, same, value = "agent", "m.reply_to_id IS ?", reply_to_id
    else:
        source, value = AGENT_FILE_SOURCE, sha256
        same = f"EXISTS (SELECT 1 FROM {PAYLOAD_TABLE} p WHERE p.message_id=m.id AND p.sha256=?)"
    earlier = first(uow, "SELECT m.id FROM telegram_messages m JOIN telegram_outbox o ON o.id=m.outbox_id WHERE m.direction='outbound' "
                    f"AND o.state='uncertain' AND m.chat_id=? AND m.message_thread_id IS ? AND m.body=? AND o.source_kind=? AND {same} "
                    "ORDER BY m.created_at, m.rowid LIMIT 1", *chat.destination, body, source, value)
    if earlier:
        raise DomainError("outcome_unknown", f"The same message is already recorded as message_id {earlier['id']} and its "
                          "delivery is uncertain: it may already have arrived. Nothing was sent. The owner settles it with "
                          "telegram_delivery_resolve.")


def due_outbox(uow, now, limit=20, *, uploads=None):
    """``uploads`` False leaves out agent files and True keeps only them."""
    scope = "" if uploads is None else f"AND source_kind{'=' if uploads else '!='}'{AGENT_FILE_SOURCE}' "
    return [decode(row) for row in query(
        uow, "SELECT * FROM telegram_outbox WHERE state='queued' AND (next_attempt_at IS NULL OR next_attempt_at<=?) "
        f"{scope}ORDER BY created_at, rowid LIMIT ?", now, limit)]


def pending_notify_count(uow, producer_id=None):
    return scalar(uow, "SELECT count(*) FROM telegram_outbox WHERE source_kind='notify' AND producer_id IS ? "
                  f"AND state IN {OPEN_STATES}", producer_id)


def enqueue_cleanup(uow, message_id, reason, *, now, not_before=None):
    if message(uow, message_id) is None:
        raise DomainError("not_found", "Only messages known to the bridge can be deleted")
    return first(uow, "SELECT * FROM telegram_cleanup_jobs WHERE message_id=?", message_id) or uow.repository(
        "telegram_cleanup_jobs").insert({"id": new_id(), "message_id": message_id, "reason": reason, "state": "queued",
                                         "not_before": not_before, "next_attempt_at": not_before, "created_at": now, "updated_at": now})


def cleanup_secret(uow, known, state, *, now):
    prompt = message(uow, known["reply_to_id"]) if known["reply_to_id"] else None
    for row in (known, prompt):
        if row is known or row and row["input_mode"] == "secret":
            enqueue_cleanup(uow, row["id"], "secret_" + state, now=now)


def requeue_cleanup(uow, outbox, *, now):
    """An edit's row names a message that another row sent, which this never touches."""
    sent = message(uow, outbox["message_id"]) if outbox["message_id"] is not None else None
    if sent is None or sent["outbox_id"] != outbox["id"]:
        return None
    job = first(uow, "SELECT * FROM telegram_cleanup_jobs WHERE message_id=? AND state='failed' AND error_code=?",
                sent["id"], CLEANUP_SEND_UNCERTAIN)
    return job and change(uow, "telegram_cleanup_jobs", job, state="queued", error_code=None, error_message=None, next_attempt_at=now)


def cancel_waiting(uow, now):
    """A submitting input is left to the bridge."""
    for row in query(uow, "SELECT * FROM telegram_owner_inputs WHERE state='queued'"):
        change(uow, "telegram_owner_inputs", row, state="cancelled", error_code="restored", deferral_reason=None, next_attempt_at=None)
        if row["sensitive"]:
            cleanup_secret(uow, message(uow, row["message_id"]), "cancelled", now=now)


def status_counts(uow):
    def by_state(table):
        return {row["state"]: row["n"] for row in query(uow, f"SELECT state, count(*) n FROM {table} GROUP BY state")}

    def sends(state, column, order):
        rows = query(uow, "SELECT id AS outbox_id, message_id, kind, revision AS receipt_revision, event_sequence, source_kind, "
                     f"{column}, chat_name AS chat, message_thread_id FROM telegram_outbox WHERE state=? ORDER BY {order} LIMIT 20", state)
        for row in rows:
            attachment = attachment_of(uow, row["message_id"]) if row["source_kind"] == AGENT_FILE_SOURCE else None
            if attachment:
                row["attachment"] = attachment
        return rows
    inputs = "FROM telegram_owner_inputs WHERE state"
    return {
        "updates_backlog": scalar(uow, "SELECT count(*) FROM telegram_updates WHERE state='received'"),
        "outbox": by_state("telegram_outbox"),
        "uncertain_sends": sends("uncertain", "created_at", "created_at, rowid"),
        "failed_sends": sends("failed", "error_code", "created_at DESC"),
        "oldest_queued_input": scalar(uow, f"SELECT min(created_at) {inputs} IN ('queued','submitting')"),
        "unavailable_targets": query(uow, f"SELECT agent_id, deferral_reason AS reason, count(*) AS queued {inputs}='queued' "
                                     "AND deferral_reason IS NOT NULL GROUP BY agent_id, deferral_reason LIMIT 20"),
        "uncertain_inputs": scalar(uow, f"SELECT count(*) {inputs}='uncertain'"),
        "undelivered_inputs": query(uow, f"SELECT purpose, state, error_code, count(*) AS count {inputs} IN ('failed','expired') "
                                    "GROUP BY purpose, state, error_code LIMIT 20"),
        "cleanup": by_state("telegram_cleanup_jobs"),
        # A cleanup stopped on an uncertain send has nothing to delete by hand yet.
        "cleanup_failures": query(
            uow, "SELECT j.message_id, j.error_code, j.reason, m.chat_name, m.chat_id, m.message_thread_id, m.telegram_message_id "
            "FROM telegram_cleanup_jobs j JOIN telegram_messages m ON m.id=j.message_id WHERE j.state='failed' "
            "AND j.error_code IS NOT ? ORDER BY j.created_at LIMIT 20", CLEANUP_SEND_UNCERTAIN)}
