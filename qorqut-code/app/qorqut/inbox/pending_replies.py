"""The host's part of a same-turn chat answer.

``inbox_resolve`` stores such an answer before its reply exists, as ``{clause_id, kind: 'answered', pending_reply: {agent_id,
conversation_id, since}}`` in the intake ledger. The capture that indexes the agent's turn calls ``settle`` in its own
transaction: the reply's ID completes the answer, and a turn that ended without a reply reopens the clause.
"""
from __future__ import annotations

from datetime import datetime
import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.inbox import intake
from qorqut_operations.inbox.intake_ledger import LEDGER_EVENT, IntakeLedger
from qorqut_operations.signoffs.dependencies import reopen_message

NO_REPLY = "reply_missing"
SUMMARY = "The turn that was to answer this message ended without a reply. The message needs attention."


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class PendingReplies:
    def settle(self, uow, agent_id, ends):
        """``ends`` are the turn ends just indexed for this agent, as ``(time, reply row ID or None)``. The first one at or
        after an answer was recorded is the end of the turn that recorded it."""
        ends = sorted(((_moment(at), at, reply) for at, reply in ends), key=lambda end: end[0])
        if not ends:
            return
        rows = uow.connection.execute(
            "SELECT source_kind,source_id FROM intake_ledger l WHERE source_kind='owner_chat' AND EXISTS (SELECT 1 FROM "
            "json_each(l.dispositions_json) d WHERE json_extract(d.value,'$.pending_reply.agent_id')=?)", (agent_id,)).fetchall()
        for row in rows:
            self._settle(uow, IntakeLedger(uow), tuple(row), ends)

    @staticmethod
    def _settle(uow, ledger, source, ends):
        row = ledger.get(source)
        filled, silent = [], {}
        for entry in row["dispositions_json"]:
            since = entry.get("pending_reply", {}).get("since")
            end = since and next((end for end in ends if end[0] >= _moment(since)), None)
            if end and end[2]:
                entry = {"clause_id": entry["clause_id"], "kind": "answered", "reply_id": "reply:" + end[2]}
            elif end:
                silent[entry["clause_id"]] = end[1]
            filled.append(entry)
        if filled != row["dispositions_json"]:
            valid = {entry["clause_id"] for entry in filled if intake.recorded(entry)}
            handled = row["completed_at"] and all(clause["id"] in valid for clause in row["clauses_json"])
            row = ledger.save(row, {"dispositions_json": filled, **({"handled_at": utc_now()} if handled else {})}, row["revision"])
            if handled:
                # The events that told of an earlier reopening, and the one an inbox message came with: a chat message has none.
                uow.connection.execute(
                    "UPDATE inbox_deliveries SET acknowledged_at=?,outcome=COALESCE(outcome,'') WHERE acknowledged_at IS NULL "
                    "AND event_id IN (SELECT id FROM inbox_events WHERE source_type=? AND source_id=? "
                    "UNION SELECT value FROM json_each(?))",
                    (utc_now(), LEDGER_EVENT, source[1], json.dumps(intake.message_events(uow, [source[1]])[source[1]])))
        if silent:
            reopen_message(uow, ledger.get(source), lambda entry: entry["clause_id"] in silent, min(silent.values()),
                           event_type=NO_REPLY, summary=SUMMARY)


__all__ = ["PendingReplies"]
