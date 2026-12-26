"""What ``inbox_list`` says of the owner's input: the state of each row, the older unfinished work and the detail of one event. It only
reads. ``service`` is the ``InboxService``, and ``ctx`` the agent that it has authorized."""

from __future__ import annotations

import json

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import is_coordinator
from .event_ids import names as event_names
from .events import latest_response
from .intake_ledger import LEDGER_EVENT, IntakeLedger, kind_of

SUMMARY_LIMIT = 200
ATTENTION_REFUSALS = 3
# What an open clause asks for, by its stored kind, and what a reopened one asks for, by the kind of its earlier disposition.
CLAUSE_ASKS = {"informational": "information", "question": "answer", "request": "track"}
EARLIER_ASKS = {"done": "result", "answered": "answer", "tracked": "track", "waiting": "dependency", "blocked": "blocker",
                "no_action": "information"}
LINK_TYPES = ("signoff", "task", "outcome", "calendar_event", "receipt")
_GIVEN = "(SELECT value FROM json_each(?))"


def _by_clause(dispositions):
    return {entry["clause_id"]: entry for entry in dispositions or ()}


def submission(uow, identity):
    row = uow.connection.execute(
        "SELECT s.status,s.lease_until,s.clauses_json,s.dispositions_json,p.status_revision,p.input_kind,p.payload_json,p.proposal_json "
        "FROM signoff_submissions p JOIN signoff_submission_state s ON s.submission_id=p.id WHERE p.id=?", (identity,)).fetchone()
    if row is None:
        return None
    ledger = IntakeLedger(uow).get(("signoff_submission", identity))
    return {**dict(row), "clauses": json.loads(row["clauses_json"] or "[]"),
            "dispositions": _by_clause(json.loads(row["dispositions_json"] or "[]")), "refusals": ledger["refusals_json"] if ledger else {}}


def owner_message(uow, source):
    """The same as ``submission`` tells, for a note, private thread message or chat message of the owner."""
    row = IntakeLedger(uow).get(source) or {}
    return {"status": "handled" if row.get("handled_at") else "pending", "clauses": row.get("clauses_json") or [],
            "dispositions": _by_clause(row.get("dispositions_json")), "refusals": row.get("refusals_json", {})}


def recorded(entry):
    """Whether the disposition stands: it is not reopened, nor waits for the host to add the reply in the chat."""
    return entry is not None and entry["kind"] != "reopened" and "pending_reply" not in entry


def status(found):
    if found is None:
        return "unavailable"
    if found["status"] in ("handled", "blocked"):
        return found["status"]
    kinds = {entry["kind"] for entry in found["dispositions"].values()}
    if "reopened" in kinds or any(entry["count"] >= ATTENTION_REFUSALS for entry in found["refusals"].values()):
        return "needs_attention"
    return "partial" if kinds else "open"


def owner_record(service, row, uow):
    """``{kind, record, notes}``: the owner's own words that an event without a submission carries, or None."""
    installation = uow.repository("installation").get("service")
    owner, source, identity = installation and installation["owner_principal_id"], row["source_type"], row["source_id"]

    def carries(kind, *notes, record=None):
        return {"kind": kind, "record": record or {"type": service.item_types.get(source, source), "id": identity}, "notes": [*notes]}

    def select(query, *values):
        return uow.connection.execute(query, values).fetchall()

    if source == LEDGER_EVENT:
        return carries(kind_of(identity), {"id": identity})
    if source == "agent_messages":
        found = select("SELECT body FROM agent_messages WHERE id=? AND sender_id=? AND current_sender_id=?", identity, owner, owner)
        return carries("owner_chat", {"id": "message:" + identity, "text": found[0]["body"]}) if found else None
    if source == "owner_conversations":
        message = service.host.owner_thread_message(row, uow)
        return message and carries("owner_thread", {"id": message["id"], "text": message["text"]}, record=message["record"])
    if source == "signoffs":
        visibility = json.loads(row["visibility_json"] or "{}")
        named = [note for note in (*visibility.get("note_ids", ()), visibility.get("response_note_id")) if note]
        prefix, notes = "signoff-note:", select("SELECT id,body FROM signoff_notes WHERE signoff_id=? AND created_by=? "
                                                f"AND id IN {_GIVEN} ORDER BY sequence", identity, owner, json.dumps(named))
    elif source == "focus_cards":
        written = row["actor_id"] == owner and "note_added" in row["event_type"].split(",")
        prefix, notes = "focus-note:", select("SELECT id,body FROM focus_notes WHERE card_id=? AND created_by=? AND created_at<=? "
                                              "ORDER BY created_at DESC LIMIT 1", identity, owner, row["created_at"]) if written else ()
    else:
        # A comment's event is about the item it stands on. Naming every scope, the item types and the item lets the index find
        # the comments without reading the whole table.
        prefix, notes = "task-note:", select(
            "SELECT id,body FROM thread_messages WHERE (project_id IS NULL OR project_id IN (SELECT id FROM projects)) "
            "AND item_type IN ('task','action','table') AND item_id=? AND event_id=? AND kind='comment' AND author_id=? "
            "AND recorder_id=? ORDER BY created_at,id", identity, row["id"], owner, owner)
    return carries("owner_note", *({"id": prefix + note["id"], "text": note["body"]} for note in notes)) if notes else None


def keeps_ledger(ctx, uow):
    """For any agent but the coordinator, an event with a note of the owner is a notification."""
    return is_coordinator(uow.connection, ctx.principal_id)


def record_status(uow, record):
    states = {status(owner_message(uow, (record["kind"], note["id"]))) for note in record["notes"]}
    return states.pop() if len(states) == 1 else "needs_attention" if "needs_attention" in states else "partial"


def _passing(table, columns, condition):
    """No index leads from these messages to their events, so one pass over the events serves all of them."""
    return (f"WITH m AS MATERIALIZED (SELECT id,{columns} FROM {table} WHERE id IN {_GIVEN}) "
            f"SELECT m.id,e.id FROM inbox_events e CROSS JOIN m WHERE {condition}")


def _kept(table):
    return f"SELECT id,event_id FROM {table} WHERE id IN {_GIVEN} AND event_id IS NOT NULL"


# The events that owner messages came with, by how the source id begins.
_EVENTS = {
    "thread": _passing("owner_conversation_messages", "conversation_id,created_at", "e.source_type='owner_conversations' "
                       "AND e.event_type='private_message' AND e.source_id=m.conversation_id AND e.created_at=m.created_at"),
    # The key begins with the project: naming every scope lets it find the messages without reading the whole table.
    "task-note": ("SELECT id,event_id FROM thread_messages WHERE (project_id IS NULL OR project_id IN (SELECT id FROM projects)) "
                  f"AND id IN {_GIVEN} AND event_id IS NOT NULL"),
    "signoff-note": _passing("signoff_notes", "signoff_id", "e.source_type='signoffs' AND e.source_id=m.signoff_id "
                             "AND e.visibility_json LIKE '%'||m.id||'%'"),
    "focus-note": _passing("focus_notes", "card_id,created_at", "e.source_type='focus_cards' AND e.source_id=m.card_id "
                           "AND e.created_at>=m.created_at"),
    "message": _kept("agent_messages"),
}


def message_events(uow, source_ids):
    """The events that were written together with each of these owner messages. One in a chat has none."""
    found = {identity: [] for identity in source_ids}
    for head, query in _EVENTS.items():
        named = [identity.removeprefix(head + ":") for identity in found if identity.startswith(head + ":")]
        for identity, event in uow.connection.execute(query, (json.dumps(named),)) if named else ():
            found[f"{head}:{identity}"].append(event)
    return found


def all_events(uow, source_ids):
    """And the later ones about the message itself, as when one of its clauses reopened."""
    found = message_events(uow, source_ids)
    for identity, event in uow.connection.execute(f"SELECT source_id,id FROM inbox_events WHERE source_type=? AND source_id IN {_GIVEN}",
                                                  (LEDGER_EVENT, json.dumps([*found]))):
        found[identity].append(event)
    return found


def _delivered(ctx, uow, event):
    return uow.connection.execute("SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? AND e.id=?",
                                  (ctx.principal_id, event)).fetchone()


def events_of(service, ctx, source, uow, events=None):
    """``(event, its owner record)`` of each event that brought the agent this message. ``events`` are its ``all_events``."""
    found = []
    for event in all_events(uow, [source[1]])[source[1]] if events is None else events:
        row = _delivered(ctx, uow, event)
        record = row and owner_record(service, row, uow)
        if record and source[1] in [note["id"] for note in record["notes"]]:
            found.append((row, record))
    return found


def version(row, found):
    """The version that a write on this event must name, or None."""
    value = found["status_revision"] if found else row["source_revision"]
    return value if value and value >= 1 else None


def _add_state(service, ctx, row, item, uow):
    identity, state, kind = item.get("submission_id"), "open", "notification"
    found = submission(uow, identity) if identity else None
    if identity:
        kind, state = "signoff_submission", status(found)
    elif record := owner_record(service, row, uow):
        kind, state = record["kind"], record_status(uow, record) if keeps_ledger(ctx, uow) else state
    item.update(kind=kind, status=state, schema_version=item.get("submission_schema_version", 1), submission_id=identity,
                owner_note=bool(item.get("has_owner_note")) or kind == "owner_note", summary=(item["summary"] or "")[:SUMMARY_LIMIT])
    if source_version := version(row, found):
        item["source_version"] = source_version


def _unfinished(service, ctx, uow, through, cap):
    """The owner's input up to the event ``through`` that is not handled and that nobody works on: first what needs attention, then
    the oldest."""
    now, waiting = timestamp(service.clock), {}
    for row in uow.connection.execute(
            "SELECT e.*,s.submission_id AS handling FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
            "JOIN signoff_submission_state s ON s.event_id=e.id WHERE d.agent_id=? AND e.id<=? AND s.status<>'handled' ORDER BY e.id",
            (ctx.principal_id, through)).fetchall():
        found = submission(uow, row["handling"])
        attention = status(found) == "needs_attention"
        if attention or found["status"] != "processing" or (found["lease_until"] or "") <= now:
            waiting[row["id"]] = not attention
    kept = [tuple(source) for source in uow.connection.execute(
        "SELECT source_kind,source_id FROM intake_ledger WHERE handled_at IS NULL AND source_kind<>'signoff_submission'"
    )] if keeps_ledger(ctx, uow) else []
    events = all_events(uow, [identity for _, identity in kept]) if kept else {}
    for source in kept:
        # Its newest event stands for the message.
        row, record = max(events_of(service, ctx, source, uow, events[source[1]]), key=lambda found: found[0]["id"], default=(None, None))
        if row and row["id"] <= through:
            waiting[row["id"]] = record_status(uow, record) != "needs_attention"
    chosen = []
    for identity in sorted(waiting, key=lambda identity: (waiting[identity], identity)):
        if len(chosen) >= cap:
            break
        row = _event(uow, identity)
        if service.event_visible(ctx, row, uow):
            chosen.append(service.page_item(ctx, row, uow))
    return chosen


def _event(uow, identity):
    return uow.connection.execute("SELECT * FROM inbox_events WHERE id=?", (identity,)).fetchone()


def listed(service, ctx, uow, *, after=0, limit=20):
    """The page above ``after``. On a later page, older unfinished work comes first and takes at most half of it; the cursor does not
    count it, so that paging ends."""
    older = _unfinished(service, ctx, uow, after, limit // 2) if after else []
    page = service.pending(ctx, uow, after=after, limit=limit - len(older))
    return {**page, "items": shown(service, ctx, uow, older + page["items"])}


def shown(service, ctx, uow, items):
    """Page items as ``inbox_list`` shows them: with their intake fields and their public id."""
    public = event_names(uow, [item["id"] for item in items])
    for item in items:
        _add_state(service, ctx, _event(uow, item["id"]), item, uow)
        item["id"] = public[item["id"]]
    return items


def of_events(service, ctx, uow, events):
    """What ``listed`` shows of exactly ``events``, in its order: those still pending for this agent and visible to it."""
    rows = uow.connection.execute('SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
        'WHERE d.agent_id=? AND d.acknowledged_at IS NULL AND e.id IN (SELECT value FROM json_each(?)) ORDER BY e.id',
        (ctx.principal_id, json.dumps(list(events)))).fetchall()
    return shown(service, ctx, uow, [service.page_item(ctx, row, uow) for row in rows
                                     if service.event_visible(ctx, row, uow)])


def _asks(found):
    asks = []
    for clause in found["clauses"]:
        disposition = found["dispositions"].get(clause["id"])
        if disposition is None or disposition["kind"] == "reopened":
            asks.append({"clause": f"c{int(clause['id'].rpartition(':')[2]) + 1}",
                         "kind": EARLIER_ASKS[disposition["was"]["kind"]] if disposition else CLAUSE_ASKS[clause["kind"]],
                         "text": clause["text"]})
    return asks


def _links(uow, identity, found):
    """The records that the dispositions and the submission's own Tasks name, and the ids of the receipts among them."""
    entries = found["dispositions"].values()
    refs = [entry["ref"] for entry in entries if entry.get("ref")]
    refs += [{"type": "task", "id": task} for task, in uow.connection.execute(
        "SELECT task_id FROM signoff_submission_tasks WHERE submission_id=? ORDER BY created_at,followup_key", (identity,))]
    links = [{"type": kind, "id": linked} for kind, linked in dict.fromkeys((ref["type"], ref["id"]) for ref in refs) if kind in LINK_TYPES]
    receipts = [link["id"] for link in links if link["type"] == "receipt"]
    receipts += [entry["evidence"]["id"] for entry in entries if (entry.get("evidence") or {}).get("kind") == "receipt"]
    return links, [*dict.fromkeys(receipts)]


def _choices(uow, row):
    """What the owner chose on a Signoff that was answered before submissions were kept, while its card still has that answer."""
    if latest_response(uow, row["source_id"]) != row["id"]:
        return {"choices_replaced": "A later response replaced this one; read the Signoff"}
    card = uow.connection.execute("SELECT preview_json,decision_json FROM signoffs WHERE id=?", (row["source_id"],)).fetchone()
    return {"form": json.loads(card["preview_json"] or "{}").get("input"), "decision": json.loads(card["decision_json"] or "null")}


def detail(service, ctx, uow, event):
    """The whole input of one event, and what it still needs."""
    row = _delivered(ctx, uow, event)
    item = service.page_item(ctx, row, uow, whole=True) if row and service.event_visible(ctx, row, uow) else None
    submitted = item and item.get("submission_id")
    found = submission(uow, submitted) if submitted else None
    if item is None or submitted and found is None:
        raise DomainError("not_found", "Inbox item is unavailable")
    public, record = event_names(uow, [row["id"]])[row["id"]], None if submitted else owner_record(service, row, uow)
    if submitted:
        value = {"input_kind": found["input_kind"], **{name: json.loads(found[f"{name}_json"]) for name in ("payload", "proposal")}}
    elif "message" in item:
        value = item["message"]
    elif record:
        value = {"record": record["record"], "notes": record["notes"]}
    else:
        value = {**item, "id": public}
        if row["source_type"] == "signoffs" and "response_submitted" in row["event_type"].split(","):
            value |= _choices(uow, row)
    source_version, identity, notes = version(row, found), submitted, record["notes"] if record and keeps_ledger(ctx, uow) else ()
    if len(notes) == 1:
        identity = notes[0]["id"]
        found = owner_message(uow, (record["kind"], identity))
    links, receipts = _links(uow, identity, found) if found else ([], [])
    refusals = sorted(found["refusals"].items()) if found else ()
    result = {"input": value, "asks": _asks(found) if found else [], "links": links, "receipt_ids": receipts, "missing_evidence": [
        {**dict(zip(("clause", "kind"), key.split(":", 1))), "fields": entry["fields"]} for key, entry in refusals]}
    if "linked_tasks" in item:
        result["linked_tasks"] = item["linked_tasks"]
    arguments = {"event_id": public}
    if source_version is not None:
        result["source_version"] = arguments["expected_version"] = source_version
    if len(notes) > 1:
        # Each of several messages is resolved by its own source.
        sources = [{"kind": record["kind"], "id": note["id"]} for note in notes]
        left = [source for source in sources if owner_message(uow, (source["kind"], source["id"]))["status"] != "handled"]
        arguments = {"source": left[0]} if left else None
    elif found and found["status"] == "handled":
        arguments = None
    if arguments:
        result["next_action"] = {"tool": "inbox_resolve", "arguments": arguments}
    refs = [{"type": "task", "id": row["source_id"], "project_id": row["project_id"]}] if row["source_type"] == "tasks" else []
    refs += [{"type": "task", "id": link["id"], "project_id": None} for link in links if link["type"] == "task"]
    written = [item["message"]["body"]] if "message" in item else []
    written += [note.get("text") for note in record["notes"]] if record else []
    if submitted:
        payload = value["payload"]
        written += [payload.get(name) for name in ("notes", "text", "feedback")]
        written += [answer.get("notes") for answer in payload.get("answers") or () if isinstance(answer, dict)]
    text = "\n".join(part for part in written if part and isinstance(part, str))
    return {**result, **(service.host.named_tasks(ctx, refs, text, uow) or {})}
