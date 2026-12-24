"""Tests for the read-only scheduled_view package and GET /api/root/scheduled authorization."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    SERVICE = True
except ImportError:
    SERVICE = False


NOW = datetime(2026, 12, 18, 18, 45, 0, tzinfo=timezone.utc)
OWNER = "owner-1"
ORDU = "ordu-1"
WORKER = "meter-1"
PROJ_ACTIVE = "proj-active"
PROJ_ARCHIVED = "proj-archived"


def _fixture_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE principals (id TEXT PRIMARY KEY, kind TEXT, display_name TEXT, active INTEGER);
        CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT, archived_at TEXT);
        CREATE TABLE agent_profiles (agent_id TEXT PRIMARY KEY, name TEXT, status TEXT, profile_json TEXT);
        CREATE TABLE schedules (
            id TEXT PRIMARY KEY, revision INTEGER, scope TEXT, project_id TEXT, name TEXT,
            created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT,
            when_json TEXT, occurrence_count INTEGER, next_at TEXT, last_slot TEXT,
            action_kind TEXT, action_ref_json TEXT, status TEXT, paused_reason TEXT,
            paused_by TEXT, approval_json TEXT, legacy_ref TEXT
        );
        CREATE TABLE schedule_firings (
            id TEXT PRIMARY KEY, schedule_id TEXT, schedule_revision INTEGER,
            slot TEXT, wall_slot TEXT, fired_at TEXT, claim_outcome TEXT,
            skipped_count INTEGER, produced_ref_json TEXT, detail TEXT
        );
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, state TEXT, created_at TEXT, started_at TEXT, ended_at TEXT, end_reason TEXT,
            type TEXT, title TEXT, workflow_ref TEXT, schedule_id TEXT
        );
        CREATE TABLE session_updates (id TEXT PRIMARY KEY, session_id TEXT, kind TEXT, text TEXT, created_at TEXT);
        CREATE TABLE workflow_runs (
            id TEXT PRIMARY KEY, workflow_ref TEXT, description TEXT, agent_id TEXT,
            state TEXT, requested_kind TEXT, schedule_id TEXT,
            queued_at TEXT, started_at TEXT, finished_at TEXT, result_json TEXT
        );
        CREATE TABLE broadcasts (
            id TEXT PRIMARY KEY, project_id TEXT, sender_id TEXT, created_by TEXT,
            delivery TEXT, message TEXT, recipients_json TEXT, created_at TEXT
        );
        CREATE TABLE broadcast_deliveries (
            broadcast_id TEXT, occurrence INTEGER, recipient_id TEXT, project_id TEXT,
            state TEXT, payload_json TEXT, detail TEXT, created_at TEXT, finished_at TEXT
        );
        CREATE TABLE reminders (
            id TEXT PRIMARY KEY, project_id TEXT, creator_id TEXT,
            authority_principal_id TEXT, recipient_id TEXT, text TEXT, linked_item_json TEXT,
            time_critical INTEGER, generation INTEGER, due_at TEXT, current_occurrence_id TEXT,
            defer_until TEXT, created_at TEXT
        );
        CREATE TABLE reminder_occurrences (
            id TEXT PRIMARY KEY, reminder_id TEXT, project_id TEXT, recipient_id TEXT,
            generation INTEGER, due_at TEXT, created_at TEXT, receipt_json TEXT,
            published_at TEXT, close_reason TEXT, closed_at TEXT
        );
        CREATE TABLE browser_cleanup_enrollments (
            agent_id TEXT PRIMARY KEY, reminder_id TEXT, created_at TEXT
        );
        CREATE TABLE routines (
            namespace TEXT, project_id TEXT, id TEXT, name TEXT, scope TEXT, target TEXT,
            job_kind TEXT, arguments_json TEXT, timeout_seconds INTEGER, metadata_json TEXT, created_at TEXT
        );
        CREATE TABLE routine_runs (
            id TEXT PRIMARY KEY, namespace TEXT, routine_id TEXT, project_id TEXT,
            trigger TEXT, slot TEXT, state TEXT, started_at TEXT, finished_at TEXT,
            result_json TEXT, cost_json TEXT
        );
        CREATE TABLE idempotency_receipts (
            principal_id TEXT, target_namespace TEXT, operation_name TEXT,
            idempotency_key TEXT, input_hash TEXT, result_json TEXT, created_at TEXT
        );
        CREATE TABLE apply_receipts (
            id TEXT PRIMARY KEY, principal_id TEXT, target_namespace TEXT, operation_name TEXT,
            payload_hash TEXT, change_set BLOB, signoff_id TEXT, state TEXT,
            result_json TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE signoffs (
            id TEXT PRIMARY KEY, proposer_principal_id TEXT, operation_name TEXT,
            state TEXT, decision_json TEXT, apply_result_json TEXT, applied_at TEXT
        );
        CREATE TABLE tasks (
            project_id TEXT, id TEXT, title TEXT, status TEXT, due TEXT,
            worker_ids_json TEXT, archived INTEGER, created_by TEXT,
            snoozed_until TEXT, snooze_generation INTEGER, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE relationships (
            project_id TEXT, id TEXT, from_type TEXT, from_id TEXT, to_type TEXT, to_id TEXT, role TEXT
        );
        CREATE TABLE task_snooze_wakes (
            project_id TEXT, task_id TEXT, snooze_generation INTEGER, snoozed_until TEXT,
            event_id INTEGER, created_at TEXT
        );
        CREATE TABLE experience_runs (
            id TEXT PRIMARY KEY, kind TEXT, state TEXT, slot TEXT, agent_id TEXT,
            queued_at TEXT, started_at TEXT, finished_at TEXT, result_json TEXT
        );
        CREATE TABLE watcher_runs (
            id TEXT PRIMARY KEY, state TEXT, slot TEXT, agent_id TEXT,
            queued_at TEXT, started_at TEXT, finished_at TEXT, result_json TEXT
        );
        CREATE TABLE context_action_digests (
            id TEXT PRIMARY KEY, day TEXT, part INTEGER, time_zone TEXT, entry_count INTEGER, created_at TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO principals VALUES (?,?,?,?)",
        [
            (OWNER, "human", "Robin", 1),
            (ORDU, "agent", "Ordubashy", 1),
            (WORKER, "agent", "Meter", 1),
            ("la-1", "agent", "Learning Applier", 1),
            ("watch-1", "agent", "Watcher", 1),
        ],
    )
    conn.executemany(
        "INSERT INTO projects VALUES (?,?,?,?)",
        [
            (PROJ_ACTIVE, "seo", "SEO", None),
            (PROJ_ARCHIVED, "old-proj", "Old Project", "2026-11-10T00:00:00Z"),
        ],
    )
    conn.executemany(
        "INSERT INTO agent_profiles VALUES (?,?,?,?)",
        [
            ("la-1", "learning-applier", "active", json.dumps({"role": {"id": "learning-applier"}, "scope": "global"})),
            ("watch-1", "watcher", "active", json.dumps({"role": {"id": "watcher"}, "scope": "global"})),
        ],
    )

    # 1. Workflows (unified schedules + schedule_firings + pre-migration workflow_runs):
    # cron active (with approval_json), interval active, once upcoming, once later, paused cron, ended within 30d, ended >30d
    conn.executemany(
        "INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("wf-cron", 2, "global", None, "Next draft report", ORDU, "2026-12-18T16:00:00Z", ORDU, "2026-12-18T18:00:00Z",
             json.dumps({"kind": "cron", "cron": "0 8-18 * * *", "timezone": "America/Manaus"}),
             2, "2026-12-18T19:00:00Z", "2026-12-18T18:00:00Z", "session",
             json.dumps({"type": "general", "workflow": "reports/next-draft", "title": "x", "arguments": {}}),
             "active", None, None, json.dumps({"signoff_id": "sig-wf-1", "approved_at": "2026-12-18T16:05:00Z"}), None),
            ("wf-interval", 1, "global", None, "Hourly health", OWNER, "2026-12-18T10:00:00Z", OWNER, "2026-12-18T10:00:00Z",
             json.dumps({"kind": "interval", "every": 6, "unit": "hours", "timezone": "UTC", "at": "2026-12-18T18:00:00Z"}),
             0, "2026-12-19T00:00:00Z", None, "session",
             json.dumps({"type": "general", "workflow": "ops/health", "title": "x", "arguments": {"deep": True}}),
             "active", None, None, None, None),
            ("wf-once-up", 1, "global", None, "One-off report", ORDU, "2026-12-18T12:00:00Z", ORDU, "2026-12-18T12:00:00Z",
             json.dumps({"kind": "once", "at": "2026-12-20T15:00:00Z", "timezone": "America/La_Paz"}),
             0, "2026-12-20T19:00:00Z", None, "session",
             json.dumps({"type": "general", "workflow": "ops/once-report", "title": "x", "arguments": {}}),
             "active", None, None, json.dumps({"approved_by": OWNER, "approved_at": "2026-12-18T12:05:00Z"}), None),
            ("wf-once-later", 1, "global", None, "New year workflow", OWNER, "2026-12-18T12:00:00Z", OWNER, "2026-12-18T12:00:00Z",
             json.dumps({"kind": "once", "at": "2027-01-05T14:00:00Z", "timezone": "UTC"}),
             0, "2027-01-05T14:00:00Z", None, "session",
             json.dumps({"type": "general", "workflow": "ops/new-year", "title": "x", "arguments": {}}),
             "active", None, None, None, None),
            ("wf-paused", 1, "global", None, "Paused audit", OWNER, "2026-12-01T10:00:00Z", OWNER, "2026-12-02T10:00:00Z",
             json.dumps({"kind": "cron", "cron": "0 9 * * 1", "timezone": "America/La_Paz"}),
             0, None, None, "session",
             json.dumps({"type": "general", "workflow": "reports/audit", "title": "x", "arguments": {}}),
             "paused", "Owner paused", OWNER, None, None),
            ("wf-ended", 2, "global", None, "Ended one-off", ORDU, "2026-12-10T10:00:00Z", ORDU, "2026-12-15T10:00:00Z",
             json.dumps({"kind": "once", "at": "2026-12-15T10:00:00Z", "timezone": "UTC"}),
             1, None, "2026-12-15T10:00:00Z", "session",
             json.dumps({"type": "general", "workflow": "ops/ended", "title": "x", "arguments": {}}),
             "ended", None, None, None, None),
            ("wf-ended-old", 1, "global", None, "Old ended", OWNER, "2026-10-01T10:00:00Z", OWNER, "2026-10-05T10:00:00Z",
             json.dumps({"kind": "once", "at": "2026-10-05T10:00:00Z", "timezone": "UTC"}),
             1, None, "2026-10-05T10:00:00Z", "session",
             json.dumps({"type": "general", "workflow": "ops/old", "title": "x", "arguments": {}}),
             "ended", None, None, None, None),
        ],
    )
    conn.execute(
        "INSERT INTO signoffs VALUES (?,?,?,?,?,?,?)",
        ("sig-wf-1", ORDU, "schedules_session_set", "applied",
         json.dumps({"at": "2026-12-18T16:05:00Z", "by": OWNER, "kind": "approve"}),
         json.dumps({"data": {}}), "2026-12-18T16:05:00Z"),
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('ses-claimed','ended','2026-12-18T18:00:01Z','2026-12-18T18:00:05Z','2026-12-18T18:10:00Z',"
        "'done','general','next-draft','reports/next-draft','wf-cron')")
    conn.execute("INSERT INTO session_updates VALUES ('upd-1','ses-claimed','done','Built page','2026-12-18T18:10:00Z')")
    conn.executemany(
        "INSERT INTO workflow_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("wfr-claimed", "reports/next-draft", "Draft report", WORKER, "done", "schedule", "wf-cron",
             "2026-12-18T18:00:00Z", "2026-12-18T18:00:05Z", "2026-12-18T18:10:00Z",
             json.dumps({"summary": "Built page"})),
            ("wfr-legacy", "reports/next-draft", "Pre-migration run", WORKER, "done", "schedule", "wf-cron",
             "2026-12-18T17:00:00Z", "2026-12-18T17:00:05Z", "2026-12-18T17:10:00Z",
             json.dumps({"summary": "Legacy pre-migration"})),
            ("wfr-manual", "reports/next-draft", "Manual", WORKER, "done", "coordinator", None,
             "2026-12-18T17:30:00Z", "2026-12-18T17:30:05Z", "2026-12-18T17:40:00Z",
             json.dumps({"summary": "Ad-hoc"})),
        ],
    )
    conn.executemany(
        "INSERT INTO schedule_firings VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("fir-claimed", "wf-cron", 2, "2026-12-18T18:00:00Z", "2026-12-18T14:00", "2026-12-18T18:00:01Z",
             "claimed", 0, json.dumps({"session_id": "ses-claimed", "workflow_run_id": "wfr-claimed"}), None),
            ("fir-overlap", "wf-cron", 2, "2026-12-18T17:50:00Z", "2026-12-18T13:50", "2026-12-18T17:50:01Z",
             "skipped_overlap", 0, None, "Previous run still running"),
            ("fir-failed", "wf-interval", 1, "2026-12-18T12:00:00Z", "2026-12-18T12:00", "2026-12-18T12:00:01Z",
             "claim_failed", 0, None, "DB error"),
            ("fir-invalid", "wf-paused", 1, "2026-12-18T09:00:00Z", "2026-12-18T05:00", "2026-12-18T09:00:01Z",
             "skipped_invalid", 0, None, "Agent deactivated"),
        ],
    )

    # 2. Message schedules (engine rows + slim broadcasts payloads): active cron, active once >7d (Later),
    # paused unfired once with a reason (Upcoming), paused once without one (Later), finished once (Ended),
    # finished interval within 30d (Ended), old removed (not Ended)
    def msg(identity, project, creator, name, message, recipient, when, count, next_at, status, reason, created, updated):
        scope = "project" if project else "global"
        conn.execute(
            "INSERT INTO broadcasts VALUES (?,?,?,?,?,?,?,?)",
            (identity, project, creator, creator, "inbox", message,
             json.dumps([{"agent_id": recipient, "project_id": project}]), created),
        )
        conn.execute(
            "INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity, 1, scope, project, name, creator, created, None, updated, json.dumps(when), count, next_at,
             None, "message", json.dumps({"broadcast_id": identity}), status, reason, None, None, None),
        )

    msg("bc-cron", None, ORDU, "Daily check", "Check mail", WORKER,
        {"kind": "cron", "cron": "0 7 * * *", "timezone": "America/La_Paz"}, 4, "2026-12-19T11:00:00Z",
        "active", None, "2026-12-01T00:00:00Z", "2026-12-18T11:00:00Z")
    msg("bc-once-later", PROJ_ACTIVE, OWNER, "New year ping", "Happy NY", WORKER,
        {"kind": "once", "at": "2027-01-02T14:00:00Z", "timezone": "UTC", "max_occurrences": 1}, 0, "2027-01-02T14:00:00Z",
        "active", None, "2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z")
    msg("bc-once-paused-up", None, ORDU, "Paused once upcoming", "Hold", WORKER,
        {"kind": "once", "at": "2026-12-20T12:00:00Z", "timezone": "UTC"}, 0, "2026-12-20T12:00:00Z",
        "paused", "Paused by the owner", "2026-12-18T00:00:00Z", "2026-12-18T01:00:00Z")
    msg("bc-once-paused-later", None, ORDU, "Paused once later", "Hold later", WORKER,
        {"kind": "once", "at": "2027-01-03T12:00:00Z", "timezone": "UTC"}, 0, "2027-01-03T12:00:00Z",
        "paused", None, "2026-12-18T00:00:00Z", "2026-12-18T01:00:00Z")
    msg("bc-once-done", None, ORDU, "Done once", "One-off sent", ORDU,
        {"kind": "once", "at": "2026-12-18T13:00:00Z", "timezone": "UTC"}, 1, None,
        "paused", "finished", "2026-12-17T00:00:00Z", "2026-12-18T13:00:00Z")
    msg("bc-interval-done", None, ORDU, "Exhausted interval", "Hourly burst", ORDU,
        {"kind": "interval", "every": 5, "unit": "minutes", "timezone": "UTC", "at": "2026-12-17T10:00:00Z",
         "max_occurrences": 5}, 5, None,
        "paused", "finished", "2026-12-17T10:00:00Z", "2026-12-17T10:25:00Z")
    msg("bc-old-cancel", None, ORDU, "Old removed", "Old", ORDU,
        {"kind": "once", "at": "2026-10-01T00:00:00Z", "timezone": "UTC"}, 0, None,
        "ended", None, "2026-10-01T00:00:00Z", "2026-10-01T00:00:00Z")
    conn.execute(
        "INSERT INTO schedule_firings VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("fir-msg-failed", "bc-cron", 1, "2026-12-18T10:00:00Z", None, "2026-12-18T10:00:01Z",
         "claim_failed", 0, None, "Recipient unavailable"),
    )
    conn.execute(
        "INSERT INTO broadcast_deliveries VALUES (?,?,?,?,?,?,?,?,?)",
        ("bc-cron", 4, WORKER, None, "delivered",
         json.dumps({"scope_project_id": None, "scheduled_at": "2026-12-18T11:00:00Z"}),
         None, "2026-12-18T11:00:01Z", "2026-12-18T11:00:02Z"),
    )

    # 3. Reminders (message schedules with action_ref_json.reminder_id + the reminders payload): a due one-off (paused/finished
    # with its occurrence open), upcoming and later one-offs, an active cleanup, a cancelled calendar alert (within 30d), a dismissed
    # one-off (within 30d, its last occurrence closed 'dismissed') and a user-paused repeating reminder.
    def rem(identity, project, creator, recipient, text, when, next_at, status, reason, created, updated, *, critical=0,
            due_at=None, occurrence=None):
        conn.execute(
            "INSERT INTO reminders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity, project, creator, creator, recipient, text, None, critical, 1, due_at, occurrence, None, created),
        )
        conn.execute(
            "INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (identity, 1, "project" if project else "global", project, text[:100], creator, created, None, updated,
             json.dumps(when), 0, next_at, None, "message",
             json.dumps({"reminder_id": identity, "target": "owner" if recipient == OWNER else "agent"}),
             status, reason, None, None, json.dumps({"table": "reminders", "id": identity})),
        )

    rem("rem-due", None, ORDU, OWNER, "Reply to partner", {"kind": "once", "at": "2026-12-18T13:00:00Z", "timezone": "UTC"},
        None, "paused", "finished", "2026-12-18T10:00:00Z", "2026-12-18T13:00:00Z",
        due_at="2026-12-18T13:00:00Z", occurrence="occ-1")
    rem("rem-upcoming", PROJ_ACTIVE, OWNER, WORKER, "Publish post",
        {"kind": "once", "at": "2026-12-20T14:00:00Z", "timezone": "UTC"}, "2026-12-20T14:00:00Z",
        "active", None, "2026-12-18T10:00:00Z", "2026-12-18T10:00:00Z")
    rem("rem-later", None, ORDU, OWNER, "January review",
        {"kind": "once", "at": "2027-01-05T14:00:00Z", "timezone": "UTC"}, "2027-01-05T14:00:00Z",
        "active", None, "2026-12-18T10:00:00Z", "2026-12-18T10:00:00Z")
    rem("rem-cleanup", None, OWNER, WORKER, "Daily browser cleanup: close tabs",
        {"kind": "cron", "cron": "20 4 * * *", "timezone": "America/La_Paz"}, "2026-12-19T08:20:00Z",
        "active", None, "2026-12-01T00:00:00Z", "2026-12-18T08:20:30Z", due_at="2026-12-18T08:20:00Z")
    rem("rem-cal", None, OWNER, OWNER, "In 5 min: Sync call at 12:00 PM",
        {"kind": "once", "at": "2026-12-18T15:55:00Z", "timezone": "UTC"}, None,
        "ended", None, "2026-12-18T14:00:00Z", "2026-12-18T16:00:09Z", critical=1, due_at="2026-12-18T15:55:00Z")
    rem("rem-done", None, ORDU, OWNER, "Call the bank", {"kind": "once", "at": "2026-12-17T15:00:00Z", "timezone": "UTC"}, None,
        "ended", None, "2026-12-16T10:00:00Z", "2026-12-17T15:30:00Z", due_at="2026-12-17T15:00:00Z")
    rem("rem-paused", None, OWNER, OWNER, "Weekly planning",
        {"kind": "cron", "cron": "0 9 * * 1", "timezone": "America/La_Paz"}, None,
        "paused", "Owner paused", "2026-12-10T10:00:00Z", "2026-12-12T10:00:00Z")
    # Engine firings: one claimed (its occurrence is the record, never listed twice) and one the engine did not claim.
    conn.executemany(
        "INSERT INTO schedule_firings VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("fir-rem-claimed", "rem-due", 1, "2026-12-18T13:00:00Z", None, "2026-12-18T13:00:01Z", "claimed", 0,
             json.dumps({"reminder_id": "rem-due", "occurrence_id": "occ-1"}), None),
            ("fir-rem-failed", "rem-upcoming", 1, "2026-12-18T09:00:00Z", None, "2026-12-18T09:00:01Z", "claim_failed", 0,
             None, "Recipient unavailable"),
        ],
    )
    conn.execute(
        "INSERT INTO browser_cleanup_enrollments VALUES (?,?,?)",
        (WORKER, "rem-cleanup", "2026-12-01T00:00:00Z"),
    )
    conn.executemany(
        "INSERT INTO reminder_occurrences VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("occ-1", "rem-due", None, OWNER, 1, "2026-12-18T13:00:00Z", "2026-12-18T13:00:01Z",
             json.dumps({"kind": "telegram"}), "2026-12-18T13:00:02Z", None, None),
            # Before the migration there was no engine firing for an occurrence: the occurrence alone is the history entry.
            ("occ-done", "rem-done", None, OWNER, 1, "2026-12-17T15:00:00Z", "2026-12-17T15:00:01Z",
             json.dumps({"kind": "telegram"}), "2026-12-17T15:00:02Z", "dismissed", "2026-12-17T15:30:00Z"),
        ],
    )

    # 4. Script schedules (routines): the program stays in routines; timing, status, the paused reason and approval are the
    # schedules row's. Active global, paused because its project is archived, paused, ended (>30d), and one created through
    # schedules_script_set with an approval and a claimed firing.
    conn.executemany(
        "INSERT INTO routines VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("global", None, "rt-active", "Nightly learnings", "global", "each-project", "learnings.extract", "{}", 7200,
             json.dumps({"why": "Extract corrections", "legacy": {"definition": {"by": "human:robin"}}}), "2026-09-07T00:00:00Z"),
            (PROJ_ARCHIVED, PROJ_ARCHIVED, "rt-archived", "Archived backup", "project", "project", "backups.pull", "{}", 900,
             json.dumps({"why": "Backup"}), "2026-09-28T00:00:00Z"),
            ("global", None, "rt-paused", "Paused metrics", "global", "root", "metrics.sync", "{}", 120,
             json.dumps({"why": "Metrics"}), "2026-09-14T00:00:00Z"),
            ("global", None, "rt-retired", "Retired routine", "global", "root", "maint", "{}", 120,
             json.dumps({"retired": True}), "2026-09-01T00:00:00Z"),
            ("global", None, "rt-new", "Weekly report", "global", "root", "reports.daily", "{}", 600,
             json.dumps({"why": "Report"}), "2026-12-17T10:00:00Z"),
        ],
    )
    conn.executemany(
        "INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("rt-active", 3, "global", None, "Nightly learnings", OWNER, "2026-09-07T00:00:00Z", OWNER, "2026-10-12T00:00:00Z",
             json.dumps({"kind": "cron", "cron": "0 0 * * *", "timezone": "America/New_York"}),
             0, "2026-12-19T05:00:00Z", "2026-12-18T05:00:00Z", "script", json.dumps({"routine_id": "rt-active"}),
             "active", None, None, None, json.dumps({"table": "routines", "id": "rt-active"})),
            ("rt-archived", 2, "project", PROJ_ARCHIVED, "Archived backup", OWNER, "2026-09-28T00:00:00Z", OWNER, "2026-12-18T17:00:00Z",
             json.dumps({"kind": "cron", "cron": "15 */6 * * *", "timezone": "UTC"}),
             0, None, "2026-11-09T18:15:00Z", "script", json.dumps({"routine_id": "rt-archived"}),
             "paused", "Its project is archived", None, None, json.dumps({"table": "routines", "id": "rt-archived"})),
            ("rt-paused", 2, "global", None, "Paused metrics", OWNER, "2026-09-14T00:00:00Z", OWNER, "2026-09-14T00:00:00Z",
             json.dumps({"kind": "cron", "cron": "45 2 * * *", "timezone": "UTC"}),
             0, None, None, "script", json.dumps({"routine_id": "rt-paused"}),
             "paused", None, None, None, json.dumps({"table": "routines", "id": "rt-paused"})),
            ("rt-retired", 2, "global", None, "Retired routine", OWNER, "2026-09-01T00:00:00Z", OWNER, "2026-09-07T00:00:00Z",
             json.dumps({"kind": "cron", "cron": "0 3 * * *", "timezone": "UTC"}),
             0, None, None, "script", json.dumps({"routine_id": "rt-retired"}),
             "ended", None, None, None, json.dumps({"table": "routines", "id": "rt-retired"})),
            ("rt-new", 1, "global", None, "Weekly report", ORDU, "2026-12-17T10:00:00Z", ORDU, "2026-12-17T10:05:00Z",
             json.dumps({"kind": "cron", "cron": "0 6 * * 1", "timezone": "UTC"}),
             1, "2026-12-21T06:00:00Z", "2026-12-14T06:00:00Z", "script", json.dumps({"routine_id": "rt-new"}),
             "active", None, None, json.dumps({"signoff_id": "sig-script-1", "approved_by": OWNER, "approved_at": "2026-12-17T10:05:00Z"}), None),
        ],
    )
    conn.executemany(
        "INSERT INTO schedule_firings VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("fir-rt-claimed", "rt-new", 1, "2026-12-14T06:00:00Z", None, "2026-12-14T06:00:01Z", "claimed", 0,
             json.dumps({"routine_run_ids": ["rtr-2", "rtr-3"], "job_ids": ["j-2", "j-3"]}), None),
            ("fir-rt-skip", "rt-archived", 2, "2026-12-18T12:15:00Z", None, "2026-12-18T12:15:01Z", "skipped_invalid", 0,
             None, "Its project is archived"),
        ],
    )
    conn.executemany(
        "INSERT INTO routine_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("rtr-2", "global", "rt-new", None, "schedule", "2026-12-14T06:00:00Z", "succeeded", "2026-12-14T06:00:02Z",
             "2026-12-14T06:02:00Z", json.dumps({"summary": "Report sent"}), json.dumps({"usd": 0.25})),
            ("rtr-3", "global", "rt-new", None, "schedule", "2026-12-14T06:00:00Z", "failed", "2026-12-14T06:00:02Z",
             "2026-12-14T06:03:00Z", json.dumps({"error": "boom"}), json.dumps({"usd": 0.5})),
        ],
    )
    conn.execute(
        "INSERT INTO signoffs VALUES (?,?,?,?,?,?,?)",
        ("sig-1", ORDU, "routines_create", "applied",
         json.dumps({"at": "2026-09-14T10:00:03Z", "by": OWNER, "kind": "approve"}),
         json.dumps({"data": {"records": [{"id": "rt-paused", "job_kind": "metrics.sync"}]}}),
         "2026-09-14T10:00:04Z"),
    )
    conn.execute(
        "INSERT INTO routine_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("rtr-1", "global", "rt-active", None, "schedule", "2026-12-18T05:00:00Z", "succeeded",
         "2026-12-18T05:00:02Z", "2026-12-18T05:04:10Z",
         json.dumps({"summary": "Filed 3"}), json.dumps({"usd": 0.2468})),
    )

    # 5. Tasks: snooze <=7d, snooze >7d + future due (both!), due today (not future due), closed (excluded)
    conn.executemany(
        "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (PROJ_ACTIVE, "t-both", "Launch campaign", "open", "2026-12-28", json.dumps([WORKER]), 0, ORDU,
             "2026-12-30T14:00:00Z", 2, "2026-12-10T00:00:00Z", "2026-12-18T10:00:00Z"),
            (None, "t-snooze", "Follow up soon", "open", "2026-12-18", "[]", 0, OWNER,
             "2026-12-20T15:00:00Z", 1, "2026-12-15T00:00:00Z", "2026-12-18T10:00:00Z"),
            (PROJ_ACTIVE, "t-due", "Write annual report", "working", "2026-12-24", "[]", 0, OWNER,
             None, 0, "2026-12-15T00:00:00Z", "2026-12-18T10:00:00Z"),
            (PROJ_ACTIVE, "t-done", "Finished task", "done", "2026-12-29", "[]", 0, OWNER,
             "2026-12-29T14:00:00Z", 1, "2026-12-15T00:00:00Z", "2026-12-18T10:00:00Z"),
        ],
    )
    conn.execute(
        "INSERT INTO relationships VALUES (?,?,?,?,?,?,?)",
        (PROJ_ACTIVE, "rel-1", "task", "t-both", "agent", ORDU, "assigned_to"),
    )
    conn.execute(
        "INSERT INTO task_snooze_wakes VALUES (?,?,?,?,?,?)",
        (PROJ_ACTIVE, "t-both", 1, "2026-12-18T18:00:00Z", 100, "2026-12-18T18:00:02Z"),
    )

    # 6. System timers history
    conn.execute(
        "INSERT INTO experience_runs VALUES (?,?,?,?,?,?,?,?,?)",
        ("exp-1", "extraction", "done", "2026-12-18T07:00:00Z", "la-1",
         "2026-12-18T07:00:10Z", "2026-12-18T07:00:15Z", "2026-12-18T07:04:00Z",
         json.dumps({"summary": "1 observation"})),
    )
    conn.execute(
        "INSERT INTO watcher_runs VALUES (?,?,?,?,?,?,?,?)",
        ("wat-1", "done", "2026-12-18T16:00:00Z", "watch-1",
         "2026-12-18T16:00:27Z", "2026-12-18T16:00:30Z", "2026-12-18T16:02:12Z",
         json.dumps({"summary": "All clear"})),
    )
    conn.execute(
        "INSERT INTO context_action_digests VALUES (?,?,?,?,?,?)",
        ("dig-1", "2026-12-17", 1, "America/La_Paz", 25, "2026-12-18T04:15:47Z"),
    )
    return conn


class ScheduledViewAdaptersTest(unittest.TestCase):
    def _view(self):
        from qorqut.scheduled_view import build_scheduled_view

        conn = _fixture_connection()
        self.addCleanup(conn.close)
        return build_scheduled_view(SimpleNamespace(connection=conn), now=NOW, operational_timezone="America/La_Paz", environ={})

    def test_finished_message_schedule_shows_as_ended(self):
        groups = self._view()["groups"]
        ended = {i["id"]: i for i in groups["ended"]}
        for identity in ("bc-once-done", "bc-interval-done"):
            self.assertEqual(ended[identity]["status"], "ended")
            self.assertEqual(ended[identity]["status_reason"], "completed")
            self.assertEqual(ended[identity]["next_times"], [])
        self.assertNotIn("bc-once-done", {i["id"] for i in groups["later"]} | {i["id"] for i in groups["upcoming"]})
        self.assertEqual(ended["bc-once-done"]["text"], "One-off sent")

    def test_paused_message_schedule_shows_its_reason(self):
        groups = self._view()["groups"]
        paused = next(i for i in groups["upcoming"] if i["id"] == "bc-once-paused-up")
        self.assertEqual((paused["status"], paused["status_reason"]), ("paused", "Paused by the owner"))
        self.assertTrue(paused["next_at"].startswith("2026-12-20T12:00:00"))
        self.assertEqual(paused["who"][0]["id"], WORKER)

    def test_claim_failed_message_firing_appears_in_history(self):
        groups = self._view()["groups"]
        entry = next(h for h in groups["history"] if h["id"] == "fir-msg-failed")
        self.assertEqual((entry["kind"], entry["schedule_id"], entry["outcome"]), ("broadcast", "bc-cron", "claim_failed"))
        self.assertEqual(entry["name"], "Daily check")
        self.assertEqual(entry["summary"], "Recipient unavailable")

    def test_reminder_items_come_from_message_schedules(self):
        groups = self._view()["groups"]
        due = next(i for i in groups["due_now"] if i["id"] == "rem-due")
        # A one-off that fired is paused/finished with its occurrence open: it shows as due, not as paused or ended.
        self.assertEqual((due["kind"], due["status"], due["text"], due["when_words"]), ("reminder", "due", "Reply to partner", "Once"))
        self.assertEqual(due["created_by"], "Ordubashy")
        self.assertEqual(due["who"][0]["id"], OWNER)
        upcoming = next(i for i in groups["upcoming"] if i["id"] == "rem-upcoming")
        self.assertEqual((upcoming["status"], upcoming["scope"], upcoming["who"][0]["id"]), ("scheduled", "project", WORKER))
        self.assertTrue(upcoming["next_at"].startswith("2026-12-20T14:00:00"))
        cleanup = next(i for i in groups["recurring"] if i["id"] == "rem-cleanup")
        self.assertEqual((cleanup["timezone"], cleanup["when_raw"]["kind"], cleanup["when_raw"]["schedule"]),
                         ("America/La_Paz", "cron", "20 4 * * *"))
        self.assertEqual(len(cleanup["next_times"]), 3)
        self.assertEqual(cleanup["last_firing"], None)
        paused = next(i for i in groups["recurring"] if i["id"] == "rem-paused")
        self.assertEqual((paused["status"], paused["status_reason"], paused["next_times"]), ("paused", "Owner paused", []))
        alert = next(i for i in groups["system"] if i["id"] == "rem-cal")
        self.assertTrue(alert["time_critical"])

    def test_ended_one_off_reminder_is_dismissed_or_cancelled(self):
        groups = self._view()["groups"]
        ended = {i["id"]: i for i in groups["ended"]}
        # Last occurrence closed 'dismissed' -> dismissed; no occurrence (cancelled before it fired) -> cancelled.
        self.assertEqual(ended["rem-done"]["status"], "dismissed")
        self.assertEqual(ended["rem-cal"]["status"], "cancelled")
        self.assertEqual(ended["rem-done"]["next_times"], [])
        self.assertTrue(ended["rem-done"]["ended_at"].startswith("2026-12-17T15:30:00"))
        self.assertNotIn("rem-done", {i["id"] for i in groups["upcoming"] + groups["later"] + groups["due_now"]})

    def test_reminder_ended_by_the_upgrade_shows_its_reason(self):
        from qorqut.scheduled_view import build_scheduled_view

        conn = _fixture_connection()
        self.addCleanup(conn.close)
        reason = "recipient receives no reminders"
        conn.execute("UPDATE schedules SET legacy_ref = ? WHERE id = 'rem-cal'", (json.dumps({"ended_by": reason, "state": "cancelled"}),))
        groups = build_scheduled_view(SimpleNamespace(connection=conn), now=NOW, operational_timezone="America/La_Paz", environ={})["groups"]
        ended = {i["id"]: i for i in groups["ended"]}
        self.assertEqual(ended["rem-cal"]["status_reason"], reason)
        self.assertIsNone(ended["rem-done"]["status_reason"])
        # A browser cleanup the upgrade ended is its own row (not folded into the collapsed line), so the reason can be read.
        conn.execute("INSERT INTO browser_cleanup_enrollments VALUES ('a-1','rem-cal','now')")
        groups = build_scheduled_view(SimpleNamespace(connection=conn), now=NOW, operational_timezone="America/La_Paz", environ={})["groups"]
        item = {i["id"]: i for i in groups["ended"]}["rem-cal"]
        self.assertEqual((item["system_kind"], item["collapse_group"], item["status_reason"]), ("browser_cleanup", None, reason))

    def test_reminder_history_lists_each_delivery_once(self):
        groups = self._view()["groups"]
        history = groups["history"]
        ids = [h["id"] for h in history]
        # The claimed engine firing is the same moment as occ-1: only the occurrence is listed.
        self.assertIn("occ-1", ids)
        self.assertNotIn("fir-rem-claimed", ids)
        # A pre-migration occurrence (no firing) and a firing the engine did not claim are listed.
        self.assertIn("occ-done", ids)
        failed = next(h for h in history if h["id"] == "fir-rem-failed")
        self.assertEqual((failed["kind"], failed["schedule_id"], failed["outcome"], failed["name"]),
                         ("reminder", "rem-upcoming", "claim_failed", "Publish post"))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(next(h for h in history if h["id"] == "occ-1")["outcome"], "published")
        self.assertEqual(next(h for h in history if h["id"] == "occ-done")["outcome"], "dismissed")

    def test_broadcast_adapter_skips_reminder_schedules(self):
        from qorqut.scheduled_view.broadcasts import read_broadcasts

        conn = _fixture_connection()
        self.addCleanup(conn.close)
        items, history = read_broadcasts(conn, now=NOW, principals={}, projects={})
        reminder_ids = {"rem-due", "rem-upcoming", "rem-later", "rem-cleanup", "rem-cal", "rem-done", "rem-paused"}
        self.assertFalse(reminder_ids & {i["id"] for i in items})
        self.assertFalse(reminder_ids & {h["schedule_id"] for h in history})
        self.assertNotIn("fir-rem-failed", {h["id"] for h in history})
        self.assertIn("bc-cron", {i["id"] for i in items})

    def test_adapters_and_grouping_on_fixture_rows(self):
        from qorqut.scheduled_view import build_scheduled_view

        conn = _fixture_connection()
        self.addCleanup(conn.close)
        uow = SimpleNamespace(connection=conn)
        data = build_scheduled_view(uow, now=NOW, operational_timezone="America/La_Paz", environ={})

        self.assertEqual(data["operational_timezone"], "America/La_Paz")
        groups = data["groups"]

        # Due now: only rem-due
        self.assertEqual([i["id"] for i in groups["due_now"]], ["rem-due"])

        # Upcoming: sorted by next_at ascending; includes wf-cron, wf-interval, wf-once-up, bc-cron,
        # bc-once-paused-up, rem-upcoming, rem-cleanup, rt-active, t-snooze, and system timers
        upcoming_ids = [i["id"] for i in groups["upcoming"]]
        for expected in ("wf-cron", "wf-interval", "wf-once-up", "bc-cron", "bc-once-paused-up",
                         "rem-upcoming", "rem-cleanup", "rt-active", "t-snooze",
                         "experience:extraction", "experience:review", "watcher:watch", "action_digest:daily"):
            self.assertIn(expected, upcoming_ids)
        paused_up = next(i for i in groups["upcoming"] if i["id"] == "bc-once-paused-up")
        self.assertEqual(paused_up["status"], "paused")
        self.assertNotIn("wf-once-later", upcoming_ids)
        self.assertNotIn("wf-ended", upcoming_ids)
        self.assertNotIn("rt-archived", upcoming_ids)
        self.assertNotIn("wf-paused", upcoming_ids)
        self.assertNotIn("t-both", upcoming_ids)
        self.assertNotIn("t-done", upcoming_ids)
        next_ats = [i["next_at"] for i in groups["upcoming"]]
        self.assertEqual(
            [datetime.fromisoformat(x.replace("Z", "+00:00")) for x in next_ats],
            sorted(datetime.fromisoformat(x.replace("Z", "+00:00")) for x in next_ats),
        )

        # Later: >7d one-offs and snoozes (including wf-once-later and paused unfired once)
        self.assertEqual(
            {i["id"] for i in groups["later"]},
            {"wf-once-later", "bc-once-later", "bc-once-paused-later", "rem-later", "t-both"},
        )
        paused_later = next(i for i in groups["later"] if i["id"] == "bc-once-paused-later")
        self.assertEqual(paused_later["status"], "paused")

        # Recurring: active & paused non-retired definitions (excludes once workflows and exhausted bc-interval-done)
        recurring_ids = {i["id"] for i in groups["recurring"]}
        self.assertEqual(
            recurring_ids,
            {"wf-cron", "wf-interval", "wf-paused", "bc-cron", "rem-cleanup", "rem-paused", "rt-active", "rt-archived", "rt-paused",
             "rt-new"},
        )

        # Ended (30d): wf-ended, finished bc-once-done and bc-interval-done, rem-cal; includes the dismissed rem-done; excludes wf-ended-old, removed bc-old-cancel, rt-retired
        self.assertEqual(
            {i["id"] for i in groups["ended"]},
            {"wf-ended", "bc-once-done", "bc-interval-done", "rem-cal", "rem-done"},
        )

        # Due dates: future due dates (t-due and t-both; t-snooze is due today so excluded; t-done is closed)
        self.assertEqual([i["id"] for i in groups["due_dates"]], ["t-due", "t-both"])

        # System: system timers + active/recent browser cleanup and calendar alert, marked for collapse
        system_by_id = {i["id"]: i for i in groups["system"]}
        self.assertEqual(
            set(system_by_id),
            {"experience:extraction", "experience:review", "watcher:watch", "action_digest:daily", "rem-cleanup", "rem-cal"},
        )
        self.assertEqual(system_by_id["rem-cleanup"]["collapse_group"], "browser_cleanup")
        self.assertEqual(system_by_id["rem-cal"]["collapse_group"], "calendar_alert")
        self.assertEqual(system_by_id["action_digest:daily"]["last_firing"]["outcome"], "filed")

        # Item fields check: next_times (3 slots), created_by, approved_by (NULL stays None), last_firing, cost_usd
        by_rec_id = {i["id"]: i for i in groups["recurring"]}
        self.assertEqual(len(by_rec_id["wf-cron"]["next_times"]), 3)
        self.assertEqual(len(by_rec_id["wf-interval"]["next_times"]), 3)
        self.assertEqual(by_rec_id["wf-cron"]["timezone"], "America/Manaus")
        self.assertEqual(by_rec_id["wf-cron"]["approved_by"], "Robin")
        self.assertIsNone(by_rec_id["wf-interval"]["approved_by"])
        self.assertEqual(by_rec_id["wf-cron"]["last_firing"]["outcome"], "claimed (ended)")
        self.assertEqual(by_rec_id["rt-paused"]["created_by"], "Ordubashy")
        self.assertEqual(by_rec_id["rt-paused"]["approved_by"], "Robin")
        self.assertEqual(by_rec_id["rt-active"]["created_by"], "Robin")
        self.assertAlmostEqual(by_rec_id["rt-active"]["last_firing"]["cost_usd"], 0.2468)

        # History: excludes manual workflow_runs (wfr-manual) and does not double-list wfr-claimed;
        # includes all 4 schedule_firings outcomes + pre-migration wfr-legacy + all other tables.
        history_ids = [h["id"] for h in groups["history"]]
        self.assertNotIn("wfr-manual", history_ids)
        self.assertNotIn("wfr-claimed", history_ids)
        self.assertEqual(
            set(history_ids),
            {
                "fir-claimed", "fir-overlap", "fir-failed", "fir-invalid", "wfr-legacy",
                "fir-msg-failed", "bc-cron:4", "occ-1", "occ-done", "fir-rem-failed", "rtr-1", "fir-rt-claimed", "fir-rt-skip", "proj-active:t-both:1", "exp-1", "wat-1",
            },
        )
        by_hist_id = {h["id"]: h for h in groups["history"]}
        self.assertEqual(by_hist_id["fir-claimed"]["outcome"], "claimed (ended)")
        self.assertEqual(by_hist_id["fir-overlap"]["outcome"], "skipped_overlap")
        self.assertEqual(by_hist_id["fir-failed"]["outcome"], "claim_failed")
        self.assertEqual(by_hist_id["fir-invalid"]["outcome"], "skipped_invalid")
        self.assertEqual(by_hist_id["wfr-legacy"]["outcome"], "done")
        self.assertAlmostEqual(by_hist_id["rtr-1"]["cost_usd"], 0.2468)
        # A script firing shows its runs together (failed wins) with their summed USD cost; its runs are not listed again.
        self.assertEqual(by_hist_id["fir-rt-claimed"]["outcome"], "failed")
        self.assertAlmostEqual(by_hist_id["fir-rt-claimed"]["cost_usd"], 0.75)
        self.assertEqual(by_hist_id["fir-rt-skip"]["outcome"], "skipped_invalid")
        self.assertNotIn("rtr-2", history_ids)
        self.assertNotIn("rtr-3", history_ids)
        # The paused reason shows in the tab; a script created through schedules_script_set shows who approved it.
        self.assertEqual(by_rec_id["rt-archived"]["status"], "paused")
        self.assertEqual(by_rec_id["rt-archived"]["status_reason"], "Its project is archived")
        self.assertEqual(by_rec_id["rt-archived"]["last_firing"]["outcome"], "skipped_invalid")
        self.assertEqual(by_rec_id["rt-new"]["approved_by"], "Robin")
        self.assertEqual(by_rec_id["rt-new"]["created_by"], "Ordubashy")


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class ScheduledRouteAuthorizationTest(unittest.TestCase):
    def setUp(self):
        from qorqut.transport.auth import OriginPolicy
        from qorqut.transport.http import HTTPAPI

        self.kind, self.principal = "human", OWNER
        self.write_calls = 0

        @contextmanager
        def read():
            repository = SimpleNamespace(get=lambda name: {"owner_principal_id": OWNER})
            yield SimpleNamespace(repository=lambda name, **options: repository)

        def transaction(**kwargs):
            self.write_calls += 1
            raise AssertionError("GET /api/root/scheduled must never open a write transaction")

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(
            database=SimpleNamespace(read=read, transaction=transaction),
            require_authority=lambda: None,
            paths=SimpleNamespace(runtime=None),
        )
        api.authentication = SimpleNamespace(
            installation_owner=lambda: (SimpleNamespace(id=OWNER, display_name="Robin"),)
        )
        api.origins = OriginPolicy(["http://127.0.0.1:1096"])
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)
        api.context = lambda actor, slug=None, owner=False: (
            SimpleNamespace(principal_kind=self.kind, principal_id=self.principal),
            None,
        )

        async def handler(request):
            return await api(request)

        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def _headers(self, **extra):
        return {"Host": "127.0.0.1:1096", "Origin": "http://127.0.0.1:1096", **extra}

    def test_owner_reads_scheduled_view_uncached_and_read_only(self):
        sample = {"generated_at": "2026-12-18T18:45:00Z", "operational_timezone": "America/La_Paz", "groups": {}, "facets": {}}
        with mock.patch("qorqut.scheduled_view.scheduled_view", return_value=sample) as view:
            resp = self.client.get("/api/root/scheduled", headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["data"], sample)
        self.assertEqual(resp.headers["cache-control"], "private, no-store")
        self.assertEqual(self.write_calls, 0)
        view.assert_called_once()

    def test_resolved_non_owner_principal_is_refused(self):
        for kind, principal in (("agent", OWNER), ("agent", ORDU), ("human", "someone-else")):
            self.kind, self.principal = kind, principal
            with mock.patch("qorqut.scheduled_view.scheduled_view") as view:
                resp = self.client.get("/api/root/scheduled", headers=self._headers())
            self.assertEqual((resp.status_code, resp.json()["error"]["code"]), (403, "forbidden"), (kind, principal))
            view.assert_not_called()

    def test_foreign_origin_is_refused(self):
        with mock.patch("qorqut.scheduled_view.scheduled_view") as view:
            resp = self.client.get(
                "/api/root/scheduled",
                headers={"Host": "127.0.0.1:1096", "Origin": "https://evil.example"},
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["error"]["code"], "invalid_origin")
        view.assert_not_called()

    def test_authorization_header_is_refused(self):
        with mock.patch("qorqut.scheduled_view.scheduled_view") as view:
            resp = self.client.get(
                "/api/root/scheduled",
                headers=self._headers(Authorization="Bearer some-token"),
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["error"]["code"], "forbidden")
        view.assert_not_called()
