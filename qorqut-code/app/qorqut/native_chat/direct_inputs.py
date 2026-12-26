"""Owner inputs that a source types to an agent itself (Telegram), and the inbox events they stand for.

Such an input names its event in its metadata (``inbox_event``), so the inbox notices do not tell the same conversation
twice. An input the conversation did not get counts for nothing, and its event is announced as any other."""
import json

from qorqut_operations.contracts import utc_now
from qorqut_operations.inbox_nudges.state import add_seconds

#: How long after a source last looked at a queued input the notices still wait for it. A source retries within half a
#: minute; one that stopped working must not keep the agent without notices.
HOLD_SECONDS = 60


def typed(conn, agent_id: str, provider: str, conversation_id: str, events=None, until: str | None = None) -> set[int]:
    """The events an input typed into this conversation stands for: of ``events`` only, and typed by ``until``, where given."""
    wanted = None if events is None else json.dumps(list(events))
    return {row[0] for row in conn.execute(
        "SELECT json_extract(i.metadata_json,'$.inbox_event') FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id "
        "WHERE i.agent_id=? AND i.state IN ('submitted','uncertain') AND s.provider=? AND s.conversation_id=? "
        # An uncertain one only once the transcript holds it; a submitted one unless the transcript of its ended session does not.
        "AND (i.state='submitted' OR i.reason='transcript_confirmed') AND json_extract(i.evidence_json,'$.unread') IS NULL "
        "AND json_extract(i.metadata_json,'$.inbox_event') IS NOT NULL "
        "AND (? IS NULL OR json_extract(i.metadata_json,'$.inbox_event') IN (SELECT value FROM json_each(?))) "
        "AND (? IS NULL OR julianday(i.settled_at)<=julianday(?))",
        (agent_id, provider, conversation_id, wanted, wanted, until, until))}


def unmatched(conn, session: dict) -> dict[str, list[str]]:
    """The inputs of one session that stand for an event still pending, by the digest of the text each one typed."""
    found: dict[str, list[str]] = {}
    for row in conn.execute(
            "SELECT i.id, json_extract(i.metadata_json,'$.text_sha256') FROM native_inputs i JOIN inbox_deliveries d "
            "ON d.agent_id=i.agent_id AND d.event_id=json_extract(i.metadata_json,'$.inbox_event') "
            "WHERE i.agent_id=? AND i.session_id=? AND i.state='submitted' AND d.acknowledged_at IS NULL "
            "ORDER BY i.sequence", (session["agent_id"], session["id"])):
        if row[1]:
            found.setdefault(row[1], []).append(row[0])
    return found


def queued(runtime, agent_id: str) -> bool:
    """Whether a source still has an input for this agent to type, and has looked at it within ``HOLD_SECONDS``."""
    selection = getattr(runtime, "selection", None)
    sources = [source for source in (selection.owner_input_sources.values() if selection is not None else ())
               if callable(getattr(source, "queued", None))]
    if not sources:
        return False
    since = add_seconds(utc_now(), -HOLD_SECONDS)
    with runtime.database.read() as uow:
        return any(source.queued(uow, agent_id, since) for source in sources)
