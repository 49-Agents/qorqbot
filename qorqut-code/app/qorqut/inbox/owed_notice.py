import hashlib
import json
import logging

from qorqut_operations.contracts import Principal
from qorqut_operations.inbox import intake
from qorqut_operations.inbox.event_ids import names as event_names
from qorqut_operations.inbox.intake_ledger import LEDGER_EVENT, IntakeLedger
from qorqut_operations.records.public_inputs import INBOX_EVENT_KIND

from qorqut.inbox.pending_replies import SUBMISSION
from qorqut.inbox.status import TITLE_MAX, untold
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.native_chat import direct_inputs, store
from qorqut.native_chat.nudges import HostVisibility, quoted

LOG = logging.getLogger("qorqut.owed_notice")

LIMIT = 10  # of each sort in one notice
NOTICE = ("Your turn ended with these still open. Record each one that is not recorded with inbox_resolve. Tell the owner only "
          "what they have not been told (pending_reply: true records it; not_needed: true when there is nothing to tell). If "
          "there is nothing left to tell them, end the turn without a reply.")


class OwedNotice:
    def __init__(self, runtime):
        self.runtime = runtime

    def turn_ended(self, session, ended_at):
        try:
            self._send(session, ended_at)
        except Exception:  # the next turn end asks again
            LOG.warning("The notice of what %s still owes could not be sent", session["agent_id"], exc_info=True)

    def _send(self, session, ended_at):
        agent = session["agent_id"]
        compaction = getattr(self.runtime, "compaction", None)
        if compaction is not None and compaction.under_way(agent):
            return  # a handoff turn: the next conversation gets it
        with self.runtime.database.read() as uow:
            if configured_ordubashy(uow) != agent or self._busy(uow.connection, agent, ended_at):
                return
            inbox = self.runtime.inbox
            ctx = inbox.context(inbox.resolver.runtime_context(Principal(agent, "agent")), uow)
            named = {row[0] for row in uow.connection.execute(
                "SELECT k.value FROM native_inputs n, json_each(n.metadata_json,'$.owed') k WHERE n.agent_id=? "
                "AND n.input_type='inbox_nudge' AND n.state NOT IN ('failed','undelivered')", (agent,))}
            owed = {"not_recorded": self._unrecorded(uow, session, ended_at), "not_told": self._untold(inbox, ctx, uow)}
        owed = {sort: {key: item for key, item in found.items() if key not in named} for sort, found in owed.items()}
        keys = [key for found in owed.values() for key in found]
        if not keys:
            return
        value = {sort: list(found.values())[:LIMIT] for sort, found in owed.items() if found}
        more = len(keys) - sum(map(len, value.values()))
        lines = [NOTICE, quoted(value)]
        if more:
            lines.append(f"{more} more: inbox_list counts and lists them.")
        digest = hashlib.sha256(json.dumps([session["id"], keys]).encode()).hexdigest()[:32]
        self.runtime.native_chat.arbiter.admit_nudge(agent, "owed:" + digest, "\n".join(lines),
                                                     expected_binding=session["id"], metadata={"owed": keys})

    @staticmethod
    def _busy(connection, agent, ended_at):
        owner = connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent,)).fetchone()
        if owner and owner[0] in ("paused", "stopped") or store.waiting_inputs(connection, agent):
            return True
        return connection.execute(
            "SELECT 1 FROM native_inputs WHERE agent_id=? AND origin='owner' "
            "AND (state='submitting' OR julianday(created_at)>julianday(?)) LIMIT 1", (agent, ended_at)).fetchone() is not None

    def _unrecorded(self, uow, session, ended_at):
        """Owner inputs shown or typed to this conversation by ``ended_at``, unrecorded and unacknowledged, oldest first."""
        agent = session["agent_id"]
        rows = [dict(row) for row in uow.connection.execute(
            "SELECT e.*, c.event_id AS public_id, c.source_version AS shown_version FROM inbox_conversation_deliveries c "
            "JOIN public_ids i ON i.kind=? AND i.id=c.event_id JOIN inbox_events e ON e.id=CAST(i.target AS INTEGER) "
            "JOIN inbox_deliveries d ON d.event_id=e.id AND d.agent_id=c.agent_id "
            "WHERE c.agent_id=? AND c.conversation_id=? AND d.acknowledged_at IS NULL "
            "AND julianday(c.delivered_at)<=julianday(?) ORDER BY e.id",
            (INBOX_EVENT_KIND, agent, session["conversation_id"], ended_at))]
        typed = direct_inputs.typed(uow.connection, agent, session["provider"], session["conversation_id"], until=ended_at)
        typed -= {row["id"] for row in rows}
        extra = [dict(row) for row in uow.connection.execute(
            "SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? "
            "AND d.acknowledged_at IS NULL AND e.id IN (SELECT value FROM json_each(?))",
            (agent, json.dumps(sorted(typed))))]
        public = event_names(uow, [row["id"] for row in extra])
        rows += [{**row, "public_id": str(public[row["id"]]), "shown_version": intake.version(row, None)} for row in extra]
        rows.sort(key=lambda row: row["id"])
        visible = HostVisibility(self.runtime.inbox).authorized(uow, agent, rows) if rows else set()
        owner = installation_owner(uow)
        return {f"event:{row['public_id']}:{row['shown_version']}":
                {"event_id": row["public_id"], "summary": (row["summary"] or "")[:TITLE_MAX]}
                for row in rows if row["id"] in visible and self._open(uow, row, owner)}

    def _open(self, uow, row, owner):
        submission = uow.connection.execute(
            "SELECT s.status, s.clauses_json, p.principal_id FROM signoff_submission_state s JOIN signoff_submissions p "
            "ON p.id=s.submission_id WHERE s.event_id=?", (row["id"],)).fetchone()
        if submission is not None:
            return submission[2] == owner and submission[0] in ("pending", "processing") and submission[1] is None
        record = intake.owner_record(self.runtime.inbox, row, uow)
        if record is None:
            return False
        # A reopened message has its record; its event stays unacknowledged until that is put right.
        return row["source_type"] == LEDGER_EVENT or any(
            IntakeLedger(uow).get((record["kind"], note["id"])) is None for note in record["notes"])

    @staticmethod
    def _untold(inbox, ctx, uow):
        return {f"{item['kind']}:{item['id']}:{item['clause']}":
                {"source": {"kind": item["kind"], "id": item["id"]}, "clause": item["clause"], "title": item["title"]}
                for item in untold(inbox, ctx, uow)}
