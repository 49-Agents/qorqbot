from collections import Counter
import logging

from qorqut_operations.records import public_ids

LOGGER = logging.getLogger(__name__)
BATCH = 500
RECORDS = tuple((table, "agent_id" if table == "agent_profiles" else "id") for table in (
    "projects principals agent_profiles signoffs signoff_notes signoff_source_links agent_messages thread_messages "
    "reminders reminder_occurrences compactions documents data_tables data_rows crm_entries crm_activity_events routines "
    "attention_memberships inbox_subscriptions broadcasts learning_candidates learning_runs experience_observations "
    "experience_classes experience_clusters experience_runs agentic_delta_proposals relationships context_reviews "
    "context_inputs context_filings context_source_versions tags owner_conversations owner_conversation_messages "
    "browser_turns workflow_runs schedules").split())
# Tables of extensions; one that is not installed has none, and is skipped.
EXTENSION_RECORDS = (("telegram_messages", "id"), ("telegram_outbox", "id"))
KINDS = (("task", (("tasks", "id"),)), ("timeline", (("timeline_entries", "id"), ("timeline_questions", "id"))),
         ("record", RECORDS), ("record", EXTENSION_RECORDS))


def backfill(database, *, log=LOGGER) -> dict:
    counts = Counter()
    for kind, table, column in ((kind, *place) for kind, places in KINDS for place in places):
        with database.read() as uow:
            query = uow.connection.execute
            more = any(row[1] == column for row in query(f'PRAGMA table_info("{table}")')) and query(
                f'SELECT 1 FROM "{table}" t LEFT JOIN public_ids p ON p.target = t."{column}" '
                f'WHERE t."{column}" IS NOT NULL AND p.target IS NULL LIMIT 1').fetchone()
        last = 0
        while more:
            with database.transaction(operation="public_ids.backfill") as uow:
                more = uow.connection.execute(f'SELECT rowid, "{column}" FROM "{table}" WHERE rowid > ? ORDER BY rowid LIMIT ?',
                                              (last, BATCH)).fetchall()
                for last, key in more:
                    if key is not None and public_ids.registered(uow.connection, key, kind) is None:
                        public_ids.public_id(uow.connection, kind, key)
                        counts[kind] += 1
    log.info("public ids: registered %d task ids, %d timeline ids, %d record ids",
             counts["task"], counts["timeline"], counts["record"])
    return {kind: counts[kind] for kind in ("task", "timeline", "record")}
