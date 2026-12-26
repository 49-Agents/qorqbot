"""The host's part of a record that waits for this turn's chat reply.

``inbox_resolve`` stores a same-turn chat answer before its reply exists, as ``{clause_id, kind: 'answered', pending_reply:
{agent_id, conversation_id, since, with?}}`` in the intake ledger (contract V2-4a). A result or blocker the owner is told of
by that reply keeps the same under ``told``, in the ledger or in the submission's own state. The capture that indexes the
agent's turn calls ``settle`` in its own transaction: the reply's ID completes both, and a turn that ended without a reply
reopens an answer and leaves a result or blocker untold.

One reply completes what waits for it on different messages only when they were named together (``with``). Otherwise nothing
says which of them it answered, so it is taken for none of them.
"""
from __future__ import annotations

from datetime import datetime
import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.inbox import intake
from qorqut_operations.inbox.intake_ledger import LEDGER_EVENT, IntakeLedger
from qorqut_operations.signoffs.dependencies import reopen_message

SUBMISSION = "signoff_submission"
NO_REPLY = "reply_missing"
SUMMARY = "The turn that was to answer this message ended without a reply. The message needs attention."
UNNAMED = "reply_unnamed"
UNNAMED_SUMMARY = ("{reply} was awaited for several messages that were not named together, so it was not taken for this one. "
                   "If it answered this message, record the answer with reply_id {reply}; otherwise answer it.")


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def awaits(entry):
    """What a stored record says about the reply it waits for, or ``None``."""
    return entry.get("pending_reply") or (entry.get("told") or {}).get("pending_reply")


def untold(entry):
    """Whether a stored record is a result or blocker the owner was not told of. One stored before records said how he was
    told is not."""
    if not entry or "told" not in entry:
        return False
    return not {"reply_id", "not_needed", "pending_reply"} & set(entry["told"] or ())


def stored(uow, source):
    """The records of one message, as ``inbox_resolve`` keeps them."""
    if source[0] == SUBMISSION:
        row = uow.connection.execute("SELECT dispositions_json FROM signoff_submission_state WHERE submission_id=?",
                                     (source[1],)).fetchone()
        return json.loads(row[0] or "[]") if row else []
    row = IntakeLedger(uow).get(source)
    return (row["dispositions_json"] or []) if row else []


def waiting(uow, agent_id):
    """``{(source kind, source ID): [entries]}`` of the messages with a record that waits for a reply of this agent."""
    mine = ("instr({0}.dispositions_json,'\"pending_reply\"') AND EXISTS (SELECT 1 FROM json_each({0}.dispositions_json) d "
            "WHERE :agent IN (json_extract(d.value,'$.pending_reply.agent_id'),"
            "json_extract(d.value,'$.told.pending_reply.agent_id')))")
    rows = uow.connection.execute(
        f"SELECT source_kind, source_id FROM intake_ledger l WHERE {mine.format('l')} UNION ALL "
        f"SELECT '{SUBMISSION}', submission_id FROM signoff_submission_state s WHERE {mine.format('s')}",
        {"agent": agent_id}).fetchall()
    return {tuple(row): [entry for entry in stored(uow, tuple(row))
                         if awaits(entry) and awaits(entry)["agent_id"] == agent_id] for row in rows}


def named_together(found):
    """The messages of ``found`` (``{source: [waiting entries]}``) that one reply may complete: the only one there is, or
    one that names another of them or is named by it."""
    if len(found) == 1:
        return set(found)
    names = {source: {name for entry in entries for name in awaits(entry).get("with", ())} for source, entries in found.items()}
    return {source for source in found
            if any(other[1] in names[source] or source[1] in names[other] for other in found if other != source)}


class PendingReplies:
    def settle(self, uow, agent_id, ends):
        """``ends`` are the turn ends just indexed for this agent, as ``(time, reply row ID or None)``. The first one at or
        after an answer was recorded is the end of the turn that recorded it."""
        ends = sorted(((_moment(at), at, reply) for at, reply in ends), key=lambda end: end[0])
        if not ends:
            return
        turns = {}
        for source, entries in waiting(uow, agent_id).items():
            for entry in entries:
                since = _moment(awaits(entry)["since"])
                end = next((end for end in ends if end[0] >= since), None)
                if end:
                    turns.setdefault(end, {}).setdefault(source, []).append(entry)
        decided = {}
        for (_, ended_at, reply), found in turns.items():
            taken = named_together(found)
            for source, entries in found.items():
                for entry in entries:
                    decided.setdefault(source, {})[entry["clause_id"]] = (
                        ended_at, reply and "reply:" + reply, source in taken)
        for source, clauses in decided.items():
            self._settle(uow, source, clauses)

    def _settle(self, uow, source, decided):
        filled, reopened = [], {}
        for entry in stored(uow, source):
            found = decided.get(entry["clause_id"])
            if found and awaits(entry):
                ended_at, reply, taken = found
                if "pending_reply" not in entry:
                    told = {"reply_id": reply} if reply and taken else {"unlinked": reply} if reply else None
                    entry = {**entry, "told": told}
                elif reply and taken:
                    entry = {"clause_id": entry["clause_id"], "kind": "answered", "reply_id": reply,
                             **{key: value for key, value in entry.items() if key == "rule"}}
                else:
                    reopened.setdefault(reply, {})[entry["clause_id"]] = ended_at
            filled.append(entry)
        if source[0] == SUBMISSION:
            uow.connection.execute("UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?",
                                   (json.dumps(filled), source[1]))
            return
        self._save(uow, source, filled)
        ledger = IntakeLedger(uow)
        for reply, clauses in reopened.items():
            reopen_message(uow, ledger.get(source), lambda entry: entry["clause_id"] in clauses, min(clauses.values()),
                           event_type=UNNAMED if reply else NO_REPLY,
                           summary=UNNAMED_SUMMARY.format(reply=reply) if reply else SUMMARY)

    @staticmethod
    def _save(uow, source, filled):
        ledger = IntakeLedger(uow)
        row = ledger.get(source)
        if filled == row["dispositions_json"]:
            return
        valid = {entry["clause_id"] for entry in filled if intake.recorded(entry)}
        handled = (not row["handled_at"] and row["completed_at"]
                   and all(clause["id"] in valid for clause in row["clauses_json"]))
        ledger.save(row, {"dispositions_json": filled, **({"handled_at": utc_now()} if handled else {})}, row["revision"])
        if handled:
            # The events that told of an earlier reopening, and the one an inbox message came with: a chat message has none.
            uow.connection.execute(
                "UPDATE inbox_deliveries SET acknowledged_at=?,outcome=COALESCE(outcome,'') WHERE acknowledged_at IS NULL "
                "AND event_id IN (SELECT id FROM inbox_events WHERE source_type=? AND source_id=? "
                "UNION SELECT value FROM json_each(?))",
                (utc_now(), LEDGER_EVENT, source[1], json.dumps(intake.message_events(uow, [source[1]])[source[1]])))


__all__ = ["PendingReplies", "awaits", "named_together", "untold", "waiting"]
