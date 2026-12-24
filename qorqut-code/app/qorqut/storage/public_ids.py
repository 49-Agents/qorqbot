"""The fill of the public id registry: six characters for every record that already reaches agents.

A store that predates the registry names nothing. This step draws each record's six characters once, in the transaction
that writes the row, so a record keeps one name for good. It is idempotent: ``public_ids.public_id`` returns the row a
record already has, so a second start registers nothing and changes nothing (and costs one index probe per table). It runs
as a service-start prepare step, after the instance is owned and writable and before any service serves.

What is named is fixed here, never discovered at runtime:

* every Task, kind ``task`` -- also a legacy Task whose key is five characters, a UUID, a slug or an imported caller id,
  which gets a name of its own; only a Task created since the pool existed keeps the key it is already named by. Old Task
  ids stay accepted as input (``public_ids.resolve`` looks a Task up by its stored id);
* every timeline entry and question, kind ``timeline``;
* the row key of every table whose ids agents type or see, kind ``record``. Ids are unique store-wide, so one record named
  from two tables (an attention run and its workflow run) is one row.

Left out on purpose: the Context stores' own ids (their own databases), inbox event numbers (counters
that stay as they are), ids an outside provider issued, idempotency and apply receipts, jobs and routine runs (too many to
name up front and never typed by an agent -- ``public_ids.public_for`` names one the first time it is shown), and every
table whose ids only the dashboard or the code itself uses.

Rows are registered per kind in batches, so a large store is read and written in short units rather than one long one."""

from __future__ import annotations

from collections import Counter
import logging

from qorqut_operations.records import public_ids

LOGGER = logging.getLogger(__name__)
BATCH = 500

# (table, column) whose row key agents type or see, by kind.
RECORDS = (
    ("projects", "id"), ("principals", "id"), ("agent_profiles", "agent_id"),
    ("signoffs", "id"), ("signoff_notes", "id"), ("signoff_source_links", "id"),
    ("agent_messages", "id"), ("thread_messages", "id"),
    ("reminders", "id"), ("reminder_occurrences", "id"), ("compactions", "id"),
    ("documents", "id"),
    ("data_tables", "id"), ("data_rows", "id"), ("crm_entries", "id"), ("crm_activity_events", "id"),
    ("routines", "id"),
    ("attention_memberships", "id"), ("attention_workflows", "run_id"),
    ("inbox_subscriptions", "id"), ("broadcasts", "id"),
    ("learning_candidates", "id"), ("learning_runs", "id"),
    ("experience_observations", "id"), ("experience_classes", "id"), ("experience_clusters", "id"), ("experience_runs", "id"),
    ("agentic_delta_proposals", "id"),
    ("relationships", "id"), ("context_reviews", "id"),
    ("context_inputs", "id"), ("context_filings", "id"), ("context_source_versions", "id"),
    ("tags", "id"),
    ("terminal_commands", "id"), ("terminal_actions", "id"),
    ("owner_conversations", "id"), ("owner_conversation_messages", "id"),
    ("browser_turns", "id"),
    ("workflow_runs", "id"), ("workflow_schedules", "id"),
)
# An extension's record table is named only while that extension is installed: a table (or column) the store does not hold
# is skipped, never created.
EXTENSION_RECORDS = (("telegram_messages", "id"), ("telegram_outbox", "id"))
KINDS = (("task", (("tasks", "id"),)), ("timeline", (("timeline_entries", "id"), ("timeline_questions", "id"))),
         ("record", RECORDS), ("record", EXTENSION_RECORDS))


def backfill(database, *, log=LOGGER) -> dict:
    """Register a public id for every record that has none; the counts of the names registered now, by kind.

    ``database`` is the runtime's store: the reads probe for work and the writes are one short transaction per batch, all
    before any service serves."""
    counts = Counter()
    for kind, tables in KINDS:
        for table, column in tables:
            with database.read() as uow:
                if not _keyed(uow.connection, table, column) or not _owed(uow.connection, table, column):
                    continue
            _fill(database, kind, table, column, counts)
    log.info("public ids: registered %d task ids, %d timeline ids, %d record ids",
             counts["task"], counts["timeline"], counts["record"])
    return {kind: counts[kind] for kind in ("task", "timeline", "record")}


def _keyed(connection, table, column) -> bool:
    """Whether the store holds this table and its key column (an extension that is not installed holds neither)."""
    return any(row[1] == column for row in connection.execute(f'PRAGMA table_info("{table}")'))


def _owed(connection, table, column) -> bool:
    """Whether any key of the table has no registry row yet: one index probe, so a store already named costs a few reads."""
    return connection.execute(
        f'SELECT 1 FROM "{table}" t WHERE t."{column}" IS NOT NULL AND NOT EXISTS '
        f'(SELECT 1 FROM public_ids p WHERE p.target = t."{column}") LIMIT 1').fetchone() is not None


def _fill(database, kind, table, column, counts) -> None:
    """One table's unnamed keys, oldest row first, in batches written by their own transaction."""
    after = 0
    while True:
        with database.transaction(operation="public_ids.backfill") as uow:
            rows = uow.connection.execute(
                f'SELECT rowid, "{column}" FROM "{table}" WHERE rowid > ? ORDER BY rowid LIMIT ?',
                (after, BATCH)).fetchall()
            if not rows:
                return
            after = rows[-1][0]
            for row in rows:
                key = row[1]
                if key is None or public_ids.registered(uow.connection, key, kind) is not None:
                    continue
                public_ids.public_id(uow.connection, kind, key)
                counts[kind] += 1


__all__ = ["BATCH", "EXTENSION_RECORDS", "KINDS", "RECORDS", "backfill"]
