"""The ``status`` counts of ``inbox_list``: whether anything is new, needs the owner or is unaccounted for.

Every caller gets ``new``. The other counts are about the owner's input, so only the current Ordubashy gets them. Counting
reads stored states and times, never the text of a message, and it changes nothing.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from qorqut_operations.inbox import intake
from qorqut_operations.inbox.intake_ledger import started_at

from qorqut.domains.owner_inputs import ROWS, OwnerInputs
from qorqut.management.identity import installation_owner

BLANK_HANDLER = "blank-ack-v1"
CHANNELS = {"owner_chat": "chat", "owner_thread": "thread", "owner_note": "note"}


def counts(service, ctx, uow, last_read):
    """The counts for this caller. ``last_read`` is when its last list read began, or ``None`` before the first one."""
    found = {"new": new(service, ctx, uow, last_read)}
    if intake.keeps_ledger(ctx, uow):
        start = started_at(uow)
        found.update(needs_owner=needs_owner(service.app, uow), unaccounted=unaccounted(service, ctx, uow, start),
                     needs_attention=needs_attention(uow, ctx), blank_acknowledged=blank_acknowledged(uow, start))
    return found


def new(service, ctx, uow, last_read):
    """What came in since then and is still to be handled: inbox events, and the owner's messages in the caller's own chat. A
    chat message counts from when the server indexed it, which is after it was written."""
    rows = uow.connection.execute(
        "SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? AND e.created_at>=? "
        "AND (d.acknowledged_at IS NULL OR EXISTS (SELECT 1 FROM signoff_submission_state s WHERE s.event_id=e.id "
        "AND s.status<>'handled'))", (ctx.principal_id, last_read or "")).fetchall()
    chat = uow.connection.execute("SELECT count(*) FROM native_owner_turns WHERE agent_id=? AND redacted=0 AND indexed_at>=?",
                                  (ctx.principal_id, last_read or started_at(uow))).fetchone()[0]
    return chat + sum(bool(service.event_visible(ctx, row, uow)) for row in rows)


def needs_owner(app, uow):
    """The owner's pending decisions and questions, and the blockers on open Tasks whose next actor is the owner. Something
    that only asks to be read and acknowledged is neither."""
    owner = installation_owner(uow)
    if owner is None:
        return 0
    reader = app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
    pending = sum(row["input_kind"] != "acknowledge" for row in app.signoffs.notifications.queue_rows(reader, uow))
    return pending + uow.connection.execute(
        "SELECT count(*) FROM task_outcomes o JOIN tasks t ON t.id=o.task_id WHERE o.state='blocked' AND o.next_actor_id=? "
        "AND t.status NOT IN ('done','cancelled') AND NOT t.archived", (owner,)).fetchone()[0]


def unaccounted(service, ctx, uow, start):
    """The owner's messages that reached Ordubashy at or after ``start`` and are not handled: every ask validly recorded and
    the set declared complete. A message that cannot be read now is left out."""
    rows = uow.connection.execute(
        "SELECT e.* FROM signoff_submissions p JOIN signoff_submission_state s ON s.submission_id=p.id "
        "JOIN inbox_events e ON e.id=s.event_id JOIN inbox_deliveries d ON d.event_id=e.id "
        "WHERE d.agent_id=? AND p.created_at>=? AND s.status<>'handled'", (ctx.principal_id, start)).fetchall()
    total = sum(bool(service.event_visible(ctx, row, uow)) for row in rows)
    reading = OwnerInputs(SimpleNamespace(application=service.app, private_conversations=service.app.private_conversations)).caller(
        ctx, uow)
    for kind, channel in CHANNELS.items():
        rows = uow.connection.execute(
            f"SELECT r.* FROM ({ROWS[channel]}) r WHERE r.at>=:start AND NOT EXISTS (SELECT 1 FROM intake_ledger l "
            "WHERE l.source_kind=:kind AND l.source_id=r.item AND l.handled_at IS NOT NULL)",
            {"owner": reading.owner, "start": start, "kind": kind}).fetchall()
        own = reached(uow, ctx, [row["item"] for row in rows]) if channel == "note" else ()
        for row in rows:
            if channel == "chat":
                total += row["agent_id"] == ctx.principal_id and not row["redacted"]
            elif channel == "thread" or row["item"] in own:
                total += reading.source(row["source_type"], row["source_id"], row["project_id"]) is not None
    return total


def reached(uow, ctx, notes):
    """Those of the notes that are Ordubashy's to record by themselves: an event brought them, and no submission carries them."""
    events = intake.message_events(uow, notes)
    listed = json.dumps([event for found in events.values() for event in found])
    brought, carried = ({row[0] for row in uow.connection.execute(query, values)} for query, values in (
        ("SELECT event_id FROM inbox_deliveries WHERE agent_id=? AND event_id IN (SELECT value FROM json_each(?))",
         (ctx.principal_id, listed)),
        ("SELECT event_id FROM signoff_submission_state WHERE event_id IN (SELECT value FROM json_each(?))", (listed,))))
    return {note for note, found in events.items() if not brought.isdisjoint(found) and carried.isdisjoint(found)}


def needs_attention(uow, ctx):
    """The inputs with an item refused three times and not corrected, or with a reopened ask."""
    submissions = uow.connection.execute(
        "SELECT s.submission_id FROM signoff_submission_state s JOIN inbox_deliveries d ON d.event_id=s.event_id "
        "WHERE d.agent_id=? AND s.status<>'handled'", (ctx.principal_id,)).fetchall()
    messages = uow.connection.execute("SELECT source_kind,source_id FROM intake_ledger WHERE handled_at IS NULL "
                                      "AND source_kind<>'signoff_submission'").fetchall()
    found = [intake.submission(uow, row[0]) for row in submissions]
    found += [intake.owner_message(uow, tuple(row)) for row in messages]
    return sum(intake.status(entry) == "needs_attention" for entry in found)


def blank_acknowledged(uow, start):
    """The answers the server closed by itself because they said nothing. They are never counted as handled work."""
    return uow.connection.execute(
        "SELECT count(*) FROM signoff_submissions p JOIN signoff_submission_state s ON s.submission_id=p.id "
        "WHERE s.handler_version=? AND p.created_at>=?", (BLANK_HANDLER, start)).fetchone()[0]


__all__ = ["counts"]
