"""Rebuildable mailbox cache and durable, non-replayable send receipts."""

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone

from .fastmail import internet_message_id


SHARED_ROLLING_LIMIT = 220


class HandoffTargetNotFound(ValueError):
    """No correlation exists yet for a handoff's target message."""


class HandoffTargetForbidden(ValueError):
    """The handoff target's correlation is owned by a different client."""


def now():
    return datetime.now(timezone.utc).isoformat()


def legacy_cold_label(send_row):
    """(workflow_owner, contact_key, project_id) for a labelled legacy /sends row, else None."""
    try:
        payload = json.loads(send_row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    stop, owner = payload.get("stop_key"), payload.get("workflow_owner")
    if payload.get("category") != "cold_outreach" or not owner or not isinstance(stop, dict):
        return None
    if not stop.get("contact_key") or not stop.get("project_id"):
        return None
    return (owner, stop["contact_key"], stop["project_id"])


class Store:
    def __init__(self, path):
        self.path = path
        self.history = None
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("Email database must not be a symlink")
        with self.connect() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and "email_engine_metadata" not in tables:
                raise ValueError("Refusing to adopt an unrelated database")
            if "mailbox_bindings" in tables and "folder_id" not in {row[1] for row in db.execute("PRAGMA table_info(mailbox_bindings)")}:
                raise ValueError("Use a fresh Fastmail database; preserve the prior provider ledger separately")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS email_engine_metadata (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL);
                INSERT OR IGNORE INTO email_engine_metadata VALUES(1,0);
                CREATE TABLE IF NOT EXISTS managed_mailboxes (
                    ref TEXT PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS mailbox_setting_requests (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mailbox_bindings (
                    ref TEXT PRIMARY KEY, folder_id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL,
                    address TEXT, purpose TEXT NOT NULL DEFAULT 'project_mail', sender_ref TEXT,
                    CHECK((purpose='project_mail' AND address IS NOT NULL AND sender_ref IS NULL)
                        OR (purpose='outreach_archive' AND address IS NULL AND sender_ref IS NOT NULL)));
                CREATE TABLE IF NOT EXISTS outreach_routes (
                    route_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    sender_ref TEXT, mailbox_ref TEXT, purpose TEXT, folder_name TEXT,
                    folder_id TEXT, folder_attempts INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL,
                    generation INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN
                    ('provisioning','ready','uncertain','failed','disabled')), blocker TEXT,
                    revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(client_id, project_id));
                CREATE TABLE IF NOT EXISTS outreach_route_requests (
                    request_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, digest TEXT NOT NULL,
                    response TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS provider_binding (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outlook_provider_binding (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_ref TEXT NOT NULL, address TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS address_bindings (
                    address TEXT PRIMARY KEY, mailbox TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    mailbox TEXT NOT NULL, id TEXT NOT NULL, folder TEXT NOT NULL,
                    content TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL, PRIMARY KEY(mailbox,id));
                CREATE INDEX IF NOT EXISTS messages_revision ON messages(mailbox,revision);
                CREATE TABLE IF NOT EXISTS folders (
                    mailbox TEXT NOT NULL, id TEXT NOT NULL, cursor TEXT,
                    synced_at TEXT, error TEXT, PRIMARY KEY(mailbox,id));
                CREATE TABLE IF NOT EXISTS mailbox_sync (
                    mailbox TEXT PRIMARY KEY, state TEXT NOT NULL,
                    synced_at TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS sends (
                    request_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    mailbox TEXT NOT NULL, digest TEXT NOT NULL,
                    payload TEXT NOT NULL, state TEXT NOT NULL,
                    draft_id TEXT, result TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sender_bindings (
                    ref TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE, account_ref TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sender_reservations (
                    request_id TEXT PRIMARY KEY REFERENCES sends(request_id), account_ref TEXT NOT NULL,
                    state TEXT NOT NULL, used_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sender_quota ON sender_reservations(account_ref,state,used_at);
                CREATE TABLE IF NOT EXISTS external_sender_sends (
                    account_ref TEXT NOT NULL, provider_id TEXT NOT NULL,
                    internet_message_id TEXT NOT NULL, sent_at TEXT NOT NULL,
                    PRIMARY KEY(account_ref,provider_id));
                CREATE TABLE IF NOT EXISTS history_outbox (
                    event_id TEXT PRIMARY KEY, digest TEXT NOT NULL, envelope TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS account_operations (
                    request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, action TEXT NOT NULL,
                    payload TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS integration_intents (
                    client_id TEXT NOT NULL, intent_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                    payload_digest TEXT NOT NULL, workflow_owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    mailbox TEXT NOT NULL, category TEXT NOT NULL, campaign_id TEXT, enrollment_id TEXT,
                    step_index INTEGER, manifest_digest TEXT, stop_contact_key TEXT NOT NULL,
                    stop_project_id TEXT NOT NULL, correlation TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL, PRIMARY KEY(client_id, intent_id));
                CREATE INDEX IF NOT EXISTS integration_intents_request ON integration_intents(request_id);
                CREATE TABLE IF NOT EXISTS integration_stops (
                    contact_key TEXT NOT NULL, project_id TEXT NOT NULL, workflow_owner TEXT NOT NULL,
                    reason TEXT NOT NULL, source_kind TEXT NOT NULL, source_id TEXT, created_at TEXT NOT NULL,
                    PRIMARY KEY(contact_key, project_id));
                CREATE TABLE IF NOT EXISTS integration_handoffs (
                    thread_or_message_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, client_id TEXT NOT NULL,
                    source_owner TEXT NOT NULL, destination_owner TEXT NOT NULL, payload_digest TEXT NOT NULL,
                    result TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(thread_or_message_id, idempotency_key));
                CREATE TABLE IF NOT EXISTS integration_cancellations (
                    client_id TEXT NOT NULL, intent_id TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(client_id, intent_id));
                CREATE TABLE IF NOT EXISTS message_correlations (
                    mailbox TEXT NOT NULL, message_id TEXT NOT NULL, is_sent_copy INTEGER NOT NULL,
                    workflow_owner TEXT, intent_id TEXT, request_id TEXT, correlation TEXT,
                    computed_at TEXT NOT NULL, PRIMARY KEY(mailbox, message_id));
                CREATE TABLE IF NOT EXISTS correlation_cursor (
                    mailbox TEXT PRIMARY KEY, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS pending_reply_references (
                    mailbox TEXT NOT NULL, message_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    internet_message_id TEXT NOT NULL, PRIMARY KEY(mailbox,message_id,internet_message_id));
                CREATE INDEX IF NOT EXISTS pending_reply_match ON pending_reply_references(
                    mailbox,project_id,internet_message_id);
                CREATE TABLE IF NOT EXISTS arrivals (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, kind TEXT NOT NULL,
                    address TEXT NOT NULL, message_id TEXT NOT NULL, thread_id TEXT, sender TEXT NOT NULL,
                    subject TEXT NOT NULL, received_at TEXT, recorded_at TEXT NOT NULL,
                    UNIQUE(account_id, message_id));
                CREATE INDEX IF NOT EXISTS arrivals_recorded ON arrivals(recorded_at);
                CREATE TABLE IF NOT EXISTS arrival_cursors (
                    account_id TEXT PRIMARY KEY, cursor TEXT NOT NULL, updated_at TEXT NOT NULL);
            """)
            # Never reinterpret a saved approval when an owner changes transport.
            # This additive column preserves every legacy payload and wire digest.
            db.execute("BEGIN IMMEDIATE")
            if "transport" not in {row[1] for row in db.execute("PRAGMA table_info(sends)")}:
                db.execute("ALTER TABLE sends ADD COLUMN transport TEXT NOT NULL DEFAULT 'fastmail' CHECK(transport IN ('fastmail','outlook_web'))")
            if "draft_internet_message_id" not in {row[1] for row in db.execute("PRAGMA table_info(sends)")}:
                db.execute("ALTER TABLE sends ADD COLUMN draft_internet_message_id TEXT")
            # Stops were once keyed by workflow_owner too; fold them onto the contact scope.
            stops = [row[1] for row in db.execute("PRAGMA table_info(integration_stops)")]
            if stops[:3] == ["workflow_owner", "contact_key", "project_id"]:
                db.execute("ALTER TABLE integration_stops RENAME TO integration_stops_pre_scope")
                db.execute("""CREATE TABLE integration_stops (
                    contact_key TEXT NOT NULL, project_id TEXT NOT NULL, workflow_owner TEXT NOT NULL,
                    reason TEXT NOT NULL, source_kind TEXT NOT NULL, source_id TEXT, created_at TEXT NOT NULL,
                    PRIMARY KEY(contact_key, project_id))""")
                db.execute("INSERT OR IGNORE INTO integration_stops(contact_key,project_id,workflow_owner,"
                    "reason,source_kind,source_id,created_at) SELECT contact_key,project_id,workflow_owner,"
                    "reason,source_kind,source_id,created_at FROM integration_stops_pre_scope ORDER BY rowid")
                db.execute("DROP TABLE integration_stops_pre_scope")
            # Archive-only routes have no address; legacy rows stay project mailboxes.
            if "purpose" not in {row[1] for row in db.execute("PRAGMA table_info(mailbox_bindings)")}:
                db.execute("ALTER TABLE mailbox_bindings RENAME TO mailbox_bindings_pre_purpose")
                db.execute("""CREATE TABLE mailbox_bindings (
                    ref TEXT PRIMARY KEY, folder_id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL,
                    address TEXT, purpose TEXT NOT NULL DEFAULT 'project_mail', sender_ref TEXT,
                    CHECK((purpose='project_mail' AND address IS NOT NULL AND sender_ref IS NULL)
                        OR (purpose='outreach_archive' AND address IS NULL AND sender_ref IS NOT NULL)))""")
                db.execute("INSERT INTO mailbox_bindings(ref,folder_id,project_id,address) "
                    "SELECT ref,folder_id,project_id,address FROM mailbox_bindings_pre_purpose ORDER BY rowid")
                db.execute("DROP TABLE mailbox_bindings_pre_purpose")
            # Handoffs once stored a single workflow_owner; split into source/destination.
            handoffs = [row[1] for row in db.execute("PRAGMA table_info(integration_handoffs)")]
            if "workflow_owner" in handoffs and "destination_owner" not in handoffs:
                db.execute("ALTER TABLE integration_handoffs RENAME TO integration_handoffs_pre_destinations")
                db.execute("""CREATE TABLE integration_handoffs (
                    thread_or_message_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, client_id TEXT NOT NULL,
                    source_owner TEXT NOT NULL, destination_owner TEXT NOT NULL, payload_digest TEXT NOT NULL,
                    result TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(thread_or_message_id, idempotency_key))""")
                # Pre-fix rows could only ever record destination == source (see F1).
                db.execute("INSERT OR IGNORE INTO integration_handoffs(thread_or_message_id,idempotency_key,"
                    "client_id,source_owner,destination_owner,payload_digest,result,created_at) SELECT "
                    "thread_or_message_id,idempotency_key,client_id,workflow_owner,workflow_owner,payload_digest,"
                    "result,created_at FROM integration_handoffs_pre_destinations ORDER BY rowid")
                db.execute("DROP TABLE integration_handoffs_pre_destinations")
        os.chmod(self.path, 0o600)

    def _history(self, db, request_id, kind):
        if self.history is None:
            return
        row = dict(db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone())
        row["payload"], row["result"] = json.loads(row["payload"]), json.loads(row["result"])
        record = self.history.seal("engine:" + str(uuid.uuid4()), kind, row)
        db.execute("INSERT INTO history_outbox VALUES(?,?,?)", record)

    def flush_history(self):
        if self.history is None:
            return
        # Copy encrypted records first; deletion follows a durable idempotent append.
        while True:
            with self.connect() as db:
                record = db.execute("SELECT event_id,digest,envelope FROM history_outbox LIMIT 1").fetchone()
            if record is None:
                return
            self.history.append_sealed(tuple(record))
            with self.connect() as db:
                db.execute("DELETE FROM history_outbox WHERE event_id=?", (record[0],))

    def bind_senders(self, senders):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for sender in senders:
                values = (sender.ref, sender.address, sender.account_ref)
                old = db.execute("SELECT ref,address,account_ref FROM sender_bindings WHERE ref=? OR address=?",
                    (sender.ref, sender.address)).fetchall()
                if old and (len(old) != 1 or tuple(old[0]) != values):
                    raise ValueError("Shared sender identity and account cannot be reassigned")
                db.execute("INSERT OR IGNORE INTO sender_bindings VALUES(?,?,?)", values)
                # Adding a quota cannot erase already-recorded sends from that address.
                for row in db.execute("SELECT * FROM sends WHERE json_extract(payload,'$.from_address')=?",
                        (sender.address,)).fetchall():
                    if row["state"] in {"failed", "canceled", "queued"}:
                        continue
                    db.execute("INSERT OR IGNORE INTO sender_reservations VALUES(?,?,?,?)",
                        (row["request_id"], sender.account_ref, "sent" if row["state"] == "sent" else "reserved", row["updated_at"]))

    def bind_provider(self, account_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT account_id FROM provider_binding WHERE singleton=1").fetchone()
            if old and old[0] != account_id:
                raise ValueError("Fastmail account identity cannot be reassigned")
            db.execute("INSERT OR IGNORE INTO provider_binding VALUES(1,?)", (account_id,))

    def bind_outlook_provider(self, config):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT account_ref,address FROM outlook_provider_binding WHERE singleton=1").fetchone()
            values = (config.account_ref, config.address)
            if old and tuple(old) != values:
                raise ValueError("Outlook account identity cannot be reassigned")
            db.execute("INSERT OR IGNORE INTO outlook_provider_binding VALUES(1,?,?)", values)

    def bind_mailboxes(self, mailboxes):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.bind_mailboxes_in(db, mailboxes)

    @staticmethod
    def bind_mailboxes_in(db, mailboxes):
        changed = False
        for box in mailboxes:
            values = (box.ref, box.folder_id, box.project_id, box.address, box.purpose, box.sender_ref)
            old = db.execute("SELECT ref,folder_id,project_id,address,purpose,sender_ref FROM mailbox_bindings "
                "WHERE ref=? OR folder_id=?", (box.ref, box.folder_id)).fetchall()
            # Purpose and archive sender are part of ownership; never reinterpret a mailbox.
            if old and (len(old) != 1 or tuple(old[0]) != values):
                raise ValueError("Existing mailbox identity or ownership cannot be reassigned")
            changed = changed or not old
            db.execute("INSERT OR IGNORE INTO mailbox_bindings(ref,folder_id,project_id,address,purpose,sender_ref) "
                "VALUES(?,?,?,?,?,?)", values)
            for address in box.owned_addresses():
                prior = db.execute("SELECT mailbox FROM address_bindings WHERE address=?", (address,)).fetchone()
                if prior and prior[0] != box.ref:
                    raise ValueError("Existing address ownership cannot be reassigned")
                db.execute("INSERT OR IGNORE INTO address_bindings VALUES(?,?)", (address, box.ref))
        return changed

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _connection(self, db):
        # Entering a borrowed SQLite connection as a context manager would
        # commit or roll back the caller's transaction on exit.
        return self.connect() if db is None else nullcontext(db)

    @contextmanager
    def write_transaction(self, db=None):
        """Join the caller's transaction or take the write lock before reading."""
        with self._connection(db) as connection:
            if db is None:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def revision(db):
        return db.execute("UPDATE email_engine_metadata SET revision=revision+1 WHERE singleton=1 RETURNING revision").fetchone()[0]

    def sync_page(self, mailbox, folder, items, cursor, *, complete):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                identity = item["id"]
                prior = db.execute("SELECT * FROM messages WHERE mailbox=? AND id=?", (mailbox, identity)).fetchone()
                deleted = "@removed" in item
                if deleted and prior is None:
                    continue
                # A move can appear first in the destination, then as a removal in the old folder.
                if deleted and prior is not None and prior["folder"] != folder:
                    continue
                if deleted:
                    value = {"id": identity}
                else:
                    value = {**(json.loads(prior["content"]) if prior and not prior["deleted"] else {}), **item}
                content = json.dumps(value, sort_keys=True, separators=(",", ":"))
                if prior and prior["content"] == content and prior["deleted"] == deleted and prior["folder"] == folder:
                    continue
                db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?) ON CONFLICT(mailbox,id) DO UPDATE SET folder=excluded.folder,content=excluded.content,deleted=excluded.deleted,revision=excluded.revision",
                    (mailbox, identity, folder, content, int(deleted), self.revision(db)))
            db.execute("INSERT INTO folders VALUES(?,?,?,?,NULL) ON CONFLICT(mailbox,id) DO UPDATE SET cursor=excluded.cursor,synced_at=COALESCE(excluded.synced_at,folders.synced_at),error=NULL",
                (mailbox, folder, cursor, now() if complete else None))

    def folder(self, mailbox, folder):
        with self.connect() as db:
            row = db.execute("SELECT * FROM folders WHERE mailbox=? AND id=?", (mailbox, folder)).fetchone()
            return dict(row) if row else None

    def reset_folder(self, mailbox, folder):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clear_folder(db, mailbox, folder)
            db.execute("UPDATE folders SET cursor=NULL,synced_at=NULL,error='resync_required' WHERE mailbox=? AND id=?", (mailbox, folder))

    def _clear_folder(self, db, mailbox, folder):
        for row in db.execute("SELECT id FROM messages WHERE mailbox=? AND folder=? AND deleted=0", (mailbox, folder)).fetchall():
            db.execute("UPDATE messages SET deleted=1,content=?,revision=? WHERE mailbox=? AND id=?",
                (json.dumps({"id": row["id"]}), self.revision(db), mailbox, row["id"]))

    def mailbox_status(self, mailbox, state, error=None):
        with self.connect() as db:
            db.execute("INSERT INTO mailbox_sync VALUES(?,?,?,?) ON CONFLICT(mailbox) DO UPDATE SET state=excluded.state,synced_at=COALESCE(excluded.synced_at,mailbox_sync.synced_at),error=excluded.error",
                (mailbox, state, now() if state == "synced" else None, error))

    def messages(self, mailbox, *, after=0, limit=100, exclude_sent_copies=False, correlated_owner=None):
        """``correlation``/``is_sent_copy`` are additive annotations; the cursor
        always advances past filtered rows, including ``correlated_owner`` filtering."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT m.*, c.is_sent_copy AS c_sent, c.workflow_owner AS c_owner, c.intent_id AS c_intent, "
                "c.request_id AS c_request, c.correlation AS c_correlation FROM messages m "
                "LEFT JOIN message_correlations c ON c.mailbox=m.mailbox AND c.message_id=m.id "
                "WHERE m.mailbox=? AND m.revision>? ORDER BY m.revision LIMIT ?", (mailbox, after, limit)).fetchall()
            items = []
            cursor = after
            for row in rows:
                cursor = row["revision"]
                sent_copy = bool(row["c_sent"])
                if exclude_sent_copies and sent_copy or correlated_owner is not None and row["c_owner"] != correlated_owner:
                    continue
                item = {"mailbox": mailbox, "revision": row["revision"], "deleted": bool(row["deleted"]),
                    "message": json.loads(row["content"]), "is_sent_copy": sent_copy}
                if row["c_owner"]:
                    item["correlation"] = {"workflow_owner": row["c_owner"], "intent_id": row["c_intent"],
                        "request_id": row["c_request"], **(json.loads(row["c_correlation"]) if row["c_correlation"] else {})}
                items.append(item)
            return {"items": items, "cursor": cursor}

    def message(self, mailbox, identity):
        with self.connect() as db:
            row = db.execute("SELECT * FROM messages WHERE mailbox=? AND id=? AND deleted=0", (mailbox, identity)).fetchone()
            return json.loads(row["content"]) if row else None

    def sync_status(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM mailbox_sync ORDER BY mailbox")]

    def begin_send(self, message, *, queued=False, db=None):
        with self.write_transaction(db) as db:
            row = db.execute("SELECT * FROM sends WHERE request_id=?", (message.request_id,)).fetchone()
            if row:
                if row["digest"] != message.digest():
                    raise ValueError("Request ID already belongs to different content")
                return dict(row), False
            db.execute("INSERT INTO sends(request_id,project_id,mailbox,digest,payload,state,updated_at,transport) VALUES(?,?,?,?,?,?,?,?)",
                (message.request_id, message.project_id, message.mailbox, message.digest(), message.model_dump_json(),
                 "queued" if queued else "creating", now(), message.transport or "fastmail"))
            self._history(db, message.request_id, "send.prepared")
            return dict(db.execute("SELECT * FROM sends WHERE request_id=?", (message.request_id,)).fetchone()), True

    @staticmethod
    def quota_usage(db, cutoff, account_ref=None):
        # Keep removed/disabled accounts in the aggregate until their usage expires.
        used = db.execute("SELECT * FROM sender_reservations WHERE "
            "(state='reserved' OR (state='sent' AND used_at>?))" +
            (" AND account_ref=?" if account_ref is not None else ""),
            (cutoff, account_ref) if account_ref is not None else (cutoff,)).fetchall()
        native_ids, internet_ids = set(), set()
        for item in used:
            saved = db.execute("SELECT * FROM sends WHERE request_id=? AND transport='outlook_web'",
                (item["request_id"],)).fetchone()
            if saved:
                result = json.loads(saved["result"])
                account = item["account_ref"]
                native_ids.update((account, value) for value in
                    (saved["draft_id"], result.get("outlook_message_id")) if value)
                for value in (saved["draft_internet_message_id"], result.get("internet_message_id"), result.get("native_internet_message_id")):
                    if value:
                        internet_ids.add((account, value.strip("<> ")))
        observed = []
        for item in db.execute("SELECT * FROM external_sender_sends WHERE sent_at>?" +
                (" AND account_ref=?" if account_ref is not None else "") + " ORDER BY sent_at DESC",
                (cutoff, account_ref) if account_ref is not None else (cutoff,)):
            native = (item["account_ref"], item["provider_id"])
            internet = (item["account_ref"], item["internet_message_id"])
            if native in native_ids or item["internet_message_id"] and internet in internet_ids:
                continue
            observed.append(item)
            if item["internet_message_id"]:
                internet_ids.add(internet)
        return used, observed

    @staticmethod
    def quota_retry(used, observed, limit):
        releases = sorted([
            *(datetime.fromisoformat(item["used_at"]) + timedelta(hours=24)
                for item in used if item["state"] == "sent"),
            *(datetime.fromisoformat(item["sent_at"]) + timedelta(hours=24) for item in observed)])
        needed = len(used) + len(observed) - limit + 1
        return releases[needed - 1].isoformat() if len(releases) >= needed else None

    def shared_quota(self):
        instant = now()
        cutoff = (datetime.fromisoformat(instant) - timedelta(hours=24)).isoformat()
        with self.connect() as db:
            db.execute("BEGIN")
            used, observed = self.quota_usage(db, cutoff)
            queued = db.execute("SELECT COUNT(*) FROM sends WHERE state='queued' AND "
                "json_extract(payload,'$.sender_ref') IS NOT NULL").fetchone()[0]
        count = len(used) + len(observed)
        return {"limit": SHARED_ROLLING_LIMIT, "window_hours": 24,
            "scope": "all_shared_senders", "used": count,
            "reserved": sum(item["state"] == "reserved" for item in used),
            "observed_external": len(observed), "remaining": max(0, SHARED_ROLLING_LIMIT - count),
            "queued": queued, "as_of": instant, "external_usage": "last_observed"}

    def reserve(self, request_id, sender):
        """Atomically claim both account and installation capacity, once per send."""
        instant = now()
        cutoff = (datetime.fromisoformat(instant) - timedelta(hours=24)).isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone()
            if row["state"] not in {"queued", "creating", "draft"}:
                return False, dict(row)
            # Quota refresh may have waited on the provider while a stop committed.
            stopped = self._cancel_stopped_in(db, row)
            if stopped is not None:
                return False, stopped
            existing = db.execute("SELECT * FROM sender_reservations WHERE request_id=?", (request_id,)).fetchone()
            if existing:
                if existing["account_ref"] != sender.account_ref or existing["state"] != "reserved":
                    raise ValueError("Invalid sender reservation")
            # One write transaction protects the aggregate across service/store instances.
            for account, limit, reason in ((None, SHARED_ROLLING_LIMIT, "shared_sender_quota"),
                    (sender.account_ref, sender.rolling_limit, "sender_quota")):
                used, observed = self.quota_usage(db, cutoff, account)
                admission_limit = limit + (1 if existing else 0)
                if len(used) + len(observed) >= admission_limit:
                    result = {"reason": reason, "retry_at": self.quota_retry(used, observed, admission_limit)}
                    db.execute("UPDATE sends SET result=?,updated_at=? WHERE request_id=?",
                        (json.dumps(result), instant, request_id))
                    return False, dict(db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone())
            if existing:
                return True, dict(row)
            db.execute("INSERT INTO sender_reservations VALUES(?,?,'reserved',?)", (request_id, sender.account_ref, instant))
            db.execute("UPDATE sends SET state=CASE WHEN state='queued' THEN 'creating' ELSE state END,result='{}',updated_at=? WHERE request_id=?",
                (instant, request_id))
            self._history(db, request_id, "send.reserved")
            return True, dict(db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone())

    def observe_external_send(self, account_ref, provider_id, internet_message_id, sent_at):
        """Count observed Outlook sends, including manual sends, without replaying any."""
        instant = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
        if instant.tzinfo is None or not account_ref or not provider_id:
            raise ValueError("Observed send requires account, provider ID and timezone")
        message_id = (internet_message_id or "").strip("<> ")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM external_sender_sends WHERE account_ref=? AND provider_id=?",
                (account_ref, provider_id)).fetchone()
            if prior and prior["internet_message_id"] and message_id and prior["internet_message_id"] != message_id:
                raise ValueError("Observed provider message identity cannot be reassigned")
            db.execute("INSERT INTO external_sender_sends VALUES(?,?,?,?) ON CONFLICT(account_ref,provider_id) "
                "DO UPDATE SET internet_message_id=CASE WHEN excluded.internet_message_id='' THEN internet_message_id ELSE excluded.internet_message_id END",
                (account_ref, provider_id, message_id, instant.astimezone(timezone.utc).isoformat()))

    def cancel_queued(self, request_id, mailbox):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM sends WHERE request_id=? AND mailbox=? AND project_id=?",
                (request_id, mailbox.ref, mailbox.project_id)).fetchone()
            if row is None:
                raise ValueError("Send not found")
            return self._cancel_if_queued_in(db, row, reason="owner_canceled")

    def cancel_send_if_queued(self, request_id, *, reason="owner_canceled", missing_ok=False, db=None):
        """Caller checks ownership. With missing_ok, return None for an intent whose send is absent."""
        with self.write_transaction(db) as db:
            row = db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                if missing_ok:
                    return None
                raise ValueError("Send not found")
            return self._cancel_if_queued_in(db, row, reason=reason)

    def _cancel_if_queued_in(self, db, row, *, reason):
        # Explicit cancellation is limited to queued sends.
        if row["state"] == "queued":
            db.execute("UPDATE sends SET state='canceled',result=?,updated_at=? WHERE request_id=?",
                (json.dumps({"reason": reason, "not_sent": True}), now(), row["request_id"]))
            self._history(db, row["request_id"], "send.canceled")
        return dict(db.execute("SELECT * FROM sends WHERE request_id=?", (row["request_id"],)).fetchone())

    def save_send(self, request_id, state, *, draft_id=None, draft_internet_message_id=None, result=None, db=None):
        with self.write_transaction(db) as db:
            db.execute("UPDATE sends SET state=?,draft_id=COALESCE(?,draft_id),draft_internet_message_id=COALESCE(draft_internet_message_id,?),result=?,updated_at=? WHERE request_id=?",
                (state, draft_id, draft_internet_message_id, json.dumps(result or {}), now(), request_id))
            if state in {"failed", "canceled"}:
                db.execute("UPDATE sender_reservations SET state='released' WHERE request_id=?", (request_id,))
            elif state == "sent":
                # Confirmation time is conservative if the provider's send timestamp is unavailable.
                db.execute("UPDATE sender_reservations SET state='sent',used_at=? WHERE request_id=? AND state='reserved'", (now(), request_id))
            self._history(db, request_id, "send." + state)
            row = self.send(request_id, db=db)
            if state == "sent" and row is not None:
                self._match_pending_replies(db, row["mailbox"], row["project_id"], (row,))
            return row

    def send(self, request_id, *, db=None):
        with self._connection(db) as db:
            row = db.execute("SELECT * FROM sends WHERE request_id=?", (request_id,)).fetchone()
            return dict(row) if row else None

    def begin_account_operation(self, request_id, digest, action, payload):
        """Durably reserve an owner account operation before provider effects."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM account_operations WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise ValueError("Request ID already belongs to different account content")
                return dict(row), False
            db.execute("INSERT INTO account_operations(request_id,digest,action,payload,state,result,updated_at) "
                "VALUES(?,?,?,?,?,'{}',?)", (request_id, digest, action, payload, "prepared", now()))
            return dict(db.execute("SELECT * FROM account_operations WHERE request_id=?", (request_id,)).fetchone()), True

    def save_account_operation(self, request_id, state, *, result=None):
        if state not in {"prepared", "completed", "failed", "uncertain"}:
            raise ValueError("Invalid account operation state")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE account_operations SET state=?,result=?,updated_at=? WHERE request_id=?",
                (state, json.dumps(result or {}, sort_keys=True), now(), request_id))
            row = db.execute("SELECT * FROM account_operations WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("Account operation not found")
            return dict(row)

    def save_account_operation_if_state(self, request_id, states, state, *, result=None):
        """Advance recovery state without overwriting a concurrent terminal receipt."""
        if state not in {"prepared", "completed", "failed", "uncertain"}:
            raise ValueError("Invalid account operation state")
        states = tuple(states)
        if not states:
            raise ValueError("At least one expected state is required")
        placeholders = ",".join("?" for _ in states)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"UPDATE account_operations SET state=?,result=?,updated_at=? "
                f"WHERE request_id=? AND state IN ({placeholders})",
                (state, json.dumps(result or {}, sort_keys=True), now(), request_id, *states))
            row = db.execute("SELECT * FROM account_operations WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("Account operation not found")
            return dict(row)

    def account_operation(self, request_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM account_operations WHERE request_id=?", (request_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def account_receipt(row):
        payload = json.loads(row["payload"])
        return {"request_id": row["request_id"], "account_id": payload.get("account_id"),
            "digest": row["digest"], "action": row["action"], "state": row["state"],
            "updated_at": row["updated_at"], "result": json.loads(row["result"])}

    def bound_account_id(self):
        """The pinned Fastmail account id, read from the ledger without any provider call."""
        with self.connect() as db:
            row = db.execute("SELECT account_id FROM provider_binding WHERE singleton=1").fetchone()
            return row[0] if row else None

    # -- New-mail arrivals (see arrivals.py); never a body, never a credential --

    ARRIVAL_SENDER_LIMIT = 320
    ARRIVAL_SUBJECT_LIMIT = 998

    def arrival_cursor(self, account_id):
        with self.connect() as db:
            row = db.execute("SELECT cursor FROM arrival_cursors WHERE account_id=?", (account_id,)).fetchone()
            return row[0] if row else None

    def record_arrivals(self, account_id, kind, address, cursor, items, *, recorded_at=None):
        """Store this pass's items and the account's new cursor in ONE transaction.

        A crash can therefore never advance the cursor without the items (lost mail) or keep items without the cursor.
        Duplicates (same account and message id) are ignored. Returns the number of new rows."""
        stamp = recorded_at or now()
        inserted = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                done = db.execute(
                    "INSERT OR IGNORE INTO arrivals(account_id,kind,address,message_id,thread_id,sender,subject,"
                    "received_at,recorded_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (account_id, kind, address, item["message_id"], item.get("thread_id"),
                        item["sender"][:self.ARRIVAL_SENDER_LIMIT], item["subject"][:self.ARRIVAL_SUBJECT_LIMIT],
                        item.get("received_at"), stamp))
                inserted += done.rowcount
            db.execute("INSERT INTO arrival_cursors(account_id,cursor,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(account_id) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at",
                (account_id, cursor, stamp))
        return inserted

    def forget_arrival_cursor(self, account_id):
        with self.connect() as db:
            return db.execute("DELETE FROM arrival_cursors WHERE account_id=?", (account_id,)).rowcount > 0

    def arrivals_after(self, after, limit):
        """Oldest first. ``latest`` is the highest sequence ever issued, so pruning never moves it backwards."""
        with self.connect() as db:
            rows = db.execute("SELECT seq,account_id,kind,address,message_id,thread_id,sender,subject,received_at "
                "FROM arrivals WHERE seq>? ORDER BY seq LIMIT ?", (after, limit)).fetchall()
            latest = db.execute("SELECT seq FROM sqlite_sequence WHERE name='arrivals'").fetchone()
        return {"items": [dict(row) for row in rows], "latest": latest[0] if latest else 0}

    def prune_arrivals(self, older_than):
        with self.connect() as db:
            return db.execute("DELETE FROM arrivals WHERE recorded_at<?", (older_than,)).rowcount

    def pending_sends(self, *, due_only=False, as_of=None):
        with self.connect() as db:
            query = "SELECT * FROM sends WHERE state IN ('queued','creating','draft','sending','accepted','uncertain')"
            params = []
            if due_only:
                # Apply the schedule before the batch limit so an old stuck row
                # cannot hide due work behind a full page of delayed rows.
                query += " AND (json_type(result,'$.reconciliation.next_check_at') IS NULL " \
                    "OR json_type(result,'$.reconciliation.next_check_at') != 'text' " \
                    "OR json_extract(result,'$.reconciliation.next_check_at') <= ?)"
                params.append(as_of or now())
            query += " ORDER BY updated_at LIMIT 100"
            return [dict(row) for row in db.execute(query, params)]

    @staticmethod
    def receipt(row):
        return {"request_id": row["request_id"], "project_id": row["project_id"], "mailbox": row["mailbox"],
            "sender_ref": json.loads(row["payload"]).get("sender_ref"),
            "transport": row["transport"],
            "state": row["state"], "draft_id": row["draft_id"], "updated_at": row["updated_at"],
            "result": json.loads(row["result"])}

    # -- Integration envelope: intents, reply-stop guard, handoff, correlation --

    def begin_integration_intent(self, *, client_id, intent_id, request_id, payload_digest, workflow_owner,
            project_id, mailbox, category, stop_contact_key, stop_project_id, correlation=None,
            campaign_id=None, enrollment_id=None, step_index=None, manifest_digest=None, db=None):
        """Reserve the intent in the caller's enqueue transaction."""
        with self.write_transaction(db) as db:
            row = db.execute("SELECT * FROM integration_intents WHERE client_id=? AND intent_id=?",
                (client_id, intent_id)).fetchone()
            if row:
                return dict(row), False
            db.execute("""INSERT INTO integration_intents(client_id,intent_id,request_id,payload_digest,
                workflow_owner,project_id,mailbox,category,campaign_id,enrollment_id,step_index,manifest_digest,
                stop_contact_key,stop_project_id,correlation,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (client_id, intent_id, request_id, payload_digest, workflow_owner, project_id, mailbox, category,
                 campaign_id, enrollment_id, step_index, manifest_digest, stop_contact_key, stop_project_id,
                 json.dumps(correlation or {}, sort_keys=True), now()))
            return dict(db.execute("SELECT * FROM integration_intents WHERE client_id=? AND intent_id=?",
                (client_id, intent_id)).fetchone()), True

    def integration_intent(self, client_id, intent_id, *, db=None):
        with self._connection(db) as db:
            row = db.execute("SELECT * FROM integration_intents WHERE client_id=? AND intent_id=?",
                (client_id, intent_id)).fetchone()
            return dict(row) if row else None

    def integration_intent_by_request(self, request_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM integration_intents WHERE request_id=?", (request_id,)).fetchone()
            return dict(row) if row else None

    def record_cancellation_tombstone(self, client_id, intent_id, *, db=None):
        """Idempotent per (client_id, intent_id); a repeat cancel keeps the first timestamp."""
        with self.write_transaction(db) as db:
            db.execute("INSERT OR IGNORE INTO integration_cancellations(client_id,intent_id,created_at) "
                "VALUES(?,?,?)", (client_id, intent_id, now()))
            return dict(db.execute("SELECT * FROM integration_cancellations WHERE client_id=? AND "
                "intent_id=?", (client_id, intent_id)).fetchone())

    def cancellation_tombstone(self, client_id, intent_id, *, db=None):
        with self._connection(db) as db:
            row = db.execute("SELECT * FROM integration_cancellations WHERE client_id=? AND "
                "intent_id=?", (client_id, intent_id)).fetchone()
            return dict(row) if row else None

    def record_stop(self, workflow_owner, contact_key, project_id, *, reason, source_kind, source_id=None):
        """Idempotent per contact/project: the first triggering owner is kept for attribution."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO integration_stops(contact_key,project_id,workflow_owner,"
                "reason,source_kind,source_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (contact_key, project_id, workflow_owner, reason, source_kind, source_id, now()))
            return dict(db.execute("SELECT * FROM integration_stops WHERE contact_key=? AND "
                "project_id=?", (contact_key, project_id)).fetchone())

    def stop_exists(self, contact_key, project_id, *, db=None):
        with self._connection(db) as db:
            return db.execute("SELECT 1 FROM integration_stops WHERE contact_key=? AND "
                "project_id=?", (contact_key, project_id)).fetchone() is not None

    @staticmethod
    def _cold_label(db, row):
        """Use the same owner and stop scope for incoming replies and outgoing dispatch."""
        intent = db.execute("SELECT * FROM integration_intents WHERE request_id=?", (row["request_id"],)).fetchone()
        if intent is not None:
            if intent["category"] != "cold_outreach":
                return None
            return intent["workflow_owner"], intent["stop_contact_key"], intent["stop_project_id"], intent["intent_id"]
        label = legacy_cold_label(row)
        return (*label, None) if label else None

    def _cancel_stopped_in(self, db, row):
        label = self._cold_label(db, row)
        if label is None:
            return None
        owner, contact, project, intent_id = label
        if not self.stop_exists(contact, project, db=db):
            return None
        result = {"reason": "stop_guard", "not_sent": True, "workflow_owner": owner}
        if intent_id is not None:
            result["intent_id"] = intent_id
        return self.save_send(row["request_id"], "canceled", result=result, db=db)

    def guard_dispatch(self, row, *, final=False):
        """Return a receipt to halt dispatch, or serialize permission with reply writers.

        Only the live dispatcher immediately before submission may pass final=True.
        A recovered 'sending' row could already have reached the provider.
        """
        with self.write_transaction() as db:
            current = self.send(row["request_id"], db=db)
            allowed = {"sending"} if final else {"queued", "creating", "draft"}
            if current["state"] != row["state"] or current["state"] not in allowed:
                return self.receipt(current)
            stopped = self._cancel_stopped_in(db, current)
            return self.receipt(stopped) if stopped is not None else None

    def begin_handoff(self, thread_or_message_id, idempotency_key, *, client_id, source_owner,
            destination_owner, payload_digest, result, mailboxes=(), project_ids=()):
        """Idempotent on ``(thread_or_message_id, idempotency_key)``; a first-time
        call must own the source, or reuse its own prior transfer (``_verify_handoff_source``)."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM integration_handoffs WHERE thread_or_message_id=? AND "
                "idempotency_key=?", (thread_or_message_id, idempotency_key)).fetchone()
            if row:
                return dict(row), False
            reused = self._verify_handoff_source(db, thread_or_message_id, client_id, source_owner,
                destination_owner, mailboxes, project_ids)
            if reused is not None:
                result = {**json.loads(reused["result"]), "already_transferred": True}
            db.execute("INSERT INTO integration_handoffs VALUES(?,?,?,?,?,?,?,?)",
                (thread_or_message_id, idempotency_key, client_id, source_owner, destination_owner,
                 payload_digest, json.dumps(result, sort_keys=True), now()))
            if reused is None and destination_owner != source_owner and mailboxes:
                self._retarget_ownership(db, thread_or_message_id, destination_owner, mailboxes)
            return dict(db.execute("SELECT * FROM integration_handoffs WHERE thread_or_message_id=? AND "
                "idempotency_key=?", (thread_or_message_id, idempotency_key)).fetchone()), True

    def _verify_handoff_source(self, db, message_id, client_id, source_owner, destination_owner,
            mailboxes, project_ids):
        """Require every correlation row to already be owned by this client (directly and,
        when resolvable, via its intent), or return this client's prior transfer row to the same destination."""
        if not mailboxes:
            raise HandoffTargetNotFound("Thread is not yet correlated to a cold-outreach reply")
        placeholders = ",".join("?" for _ in mailboxes)
        rows = db.execute(f"SELECT * FROM message_correlations WHERE message_id=? AND mailbox IN "
            f"({placeholders}) AND workflow_owner IS NOT NULL", (message_id, *mailboxes)).fetchall()
        if not rows:
            raise HandoffTargetNotFound("Thread is not yet correlated to a cold-outreach reply")
        if all(row["workflow_owner"] == source_owner for row in rows):
            for row in rows:
                self._verify_handoff_intent_owner(db, row, client_id, mailboxes, project_ids)
            return None
        if destination_owner != source_owner and all(row["workflow_owner"] == destination_owner for row in rows):
            prior = db.execute("SELECT * FROM integration_handoffs WHERE thread_or_message_id=? AND "
                "client_id=? AND destination_owner=? ORDER BY created_at LIMIT 1",
                (message_id, client_id, destination_owner)).fetchone()
            if prior is not None:
                return prior
        raise HandoffTargetForbidden("Thread is owned by a different workflow owner")

    @staticmethod
    def _verify_handoff_intent_owner(db, row, client_id, mailboxes, project_ids):
        if not row["request_id"]:
            return
        intent = db.execute("SELECT client_id, mailbox, project_id FROM integration_intents "
            "WHERE request_id=?", (row["request_id"],)).fetchone()
        if intent is None:
            return
        if intent["client_id"] != client_id or intent["mailbox"] not in mailboxes:
            raise HandoffTargetForbidden("Thread's originating intent belongs to a different client")
        if project_ids and intent["project_id"] not in project_ids:
            raise HandoffTargetForbidden("Thread's originating intent is outside this client's projects")

    def _retarget_ownership(self, db, message_id, destination_owner, mailboxes):
        """Re-point an existing reply correlation's c_owner; bump revision so it re-syncs."""
        placeholders = ",".join("?" for _ in mailboxes)
        updated = db.execute(f"UPDATE message_correlations SET workflow_owner=? WHERE message_id=? AND "
            f"workflow_owner IS NOT NULL AND mailbox IN ({placeholders}) RETURNING mailbox",
            (destination_owner, message_id, *mailboxes)).fetchall()
        for (mailbox,) in updated:
            db.execute("UPDATE messages SET revision=? WHERE mailbox=? AND id=?",
                (self.revision(db), mailbox, message_id))

    @staticmethod
    def _reply_references(content):
        if content.get("requestId"):
            return set()
        return {identity for key in ("inReplyTo", "references") for value in content.get(key) or []
            if (identity := internet_message_id(value))}

    @staticmethod
    def _sent_identity(row):
        return (internet_message_id(json.loads(row["result"]).get("internet_message_id"))
            or internet_message_id(row["draft_internet_message_id"]))

    def _apply_reply(self, db, mailbox, message_id, identity, request_id, label):
        owner, contact, project, intent_id = label
        correlation = {"matched_internet_message_id": identity, "sent_request_id": request_id}
        db.execute("UPDATE message_correlations SET workflow_owner=?,intent_id=?,request_id=?,"
            "correlation=?,computed_at=? WHERE mailbox=? AND message_id=?",
            (owner, intent_id, request_id, json.dumps(correlation), now(), mailbox, message_id))
        db.execute("INSERT OR IGNORE INTO integration_stops(contact_key,project_id,workflow_owner,"
            "reason,source_kind,source_id,created_at) VALUES(?,?,?,?,?,?,?)",
            (contact, project, owner, "reply_detected", "reply", message_id, now()))
        db.execute("DELETE FROM pending_reply_references WHERE mailbox=? AND message_id=?", (mailbox, message_id))
        # A poller may already have passed the unannotated message.
        db.execute("UPDATE messages SET revision=? WHERE mailbox=? AND id=?",
            (self.revision(db), mailbox, message_id))

    def _match_pending_replies(self, db, mailbox, project_id, sends):
        """Visit sent IDs in ledger order, then apply matches in inbound revision order.

        Stage only candidate IDs in SQLite. Never hold a mailbox of bodies in
        memory or change message revisions while walking their index.
        """
        db.execute("CREATE TEMP TABLE reply_matches (revision INTEGER, message_id TEXT, "
            "internet_message_id TEXT, request_id TEXT)")
        for sent in sends:
            identity = self._sent_identity(sent)
            if identity:
                db.execute("INSERT INTO reply_matches SELECT m.revision,m.id,?,? FROM pending_reply_references p "
                    "JOIN messages m ON m.mailbox=p.mailbox AND m.id=p.message_id "
                    "JOIN message_correlations c ON c.mailbox=p.mailbox AND c.message_id=p.message_id "
                    "WHERE p.mailbox=? AND p.project_id=? AND p.internet_message_id=? AND m.deleted=0 "
                    "AND c.is_sent_copy=0 AND c.workflow_owner IS NULL",
                    (identity, sent["request_id"], mailbox, project_id, identity))

        matched_revision = None
        for match in db.execute("SELECT * FROM reply_matches ORDER BY revision,rowid"):
            if match["revision"] == matched_revision:
                continue
            request_id = match["request_id"]
            label = self._cold_label(db, self.send(request_id, db=db))
            if label is None:
                continue
            # A newer page may have committed before its correlation pass.
            message_id, identity = match["message_id"], match["internet_message_id"]
            content = db.execute("SELECT content FROM messages WHERE mailbox=? AND id=?",
                (mailbox, message_id)).fetchone()[0]
            if identity in self._reply_references(json.loads(content)):
                self._apply_reply(db, mailbox, message_id, identity, request_id, label)
                matched_revision = match["revision"]
        db.execute("DROP TABLE temp.reply_matches")

    def correlate_replies(self, mailbox, project_id, *, recover=False):
        """Index unmatched references and correlate them with already confirmed sends.

        On startup include old misses behind the cursor. Owned replies (including
        handoffs) and sent copies are final, even on a label-only replay.
        """
        with self.write_transaction() as db:
            cursor = db.execute("SELECT revision FROM correlation_cursor WHERE mailbox=?", (mailbox,)).fetchone()
            after = cursor[0] if cursor else 0
            rows = db.execute("SELECT m.id,m.deleted,m.content,c.message_id FROM messages m "
                "LEFT JOIN message_correlations c ON c.mailbox=m.mailbox AND c.message_id=m.id "
                "WHERE m.mailbox=? AND m.revision>? AND c.workflow_owner IS NULL "
                "AND COALESCE(c.is_sent_copy,0)=0 ORDER BY m.revision", (mailbox, 0 if recover else after))
            pending = False
            for row in rows:
                message_id = row["id"]
                if row["message_id"] is not None:
                    db.execute("DELETE FROM pending_reply_references WHERE mailbox=? AND message_id=?",
                        (mailbox, message_id))
                if row["deleted"]:
                    continue
                content = json.loads(row["content"])
                is_copy = bool(content.get("requestId"))
                if row["message_id"] is None:
                    db.execute("INSERT INTO message_correlations VALUES(?,?,?,NULL,NULL,NULL,NULL,?)",
                        (mailbox, message_id, int(is_copy), now()))
                elif is_copy:
                    db.execute("UPDATE message_correlations SET is_sent_copy=1,computed_at=? "
                        "WHERE mailbox=? AND message_id=?", (now(), mailbox, message_id))
                references = self._reply_references(content)
                if references:
                    db.executemany("INSERT INTO pending_reply_references VALUES(?,?,?,?)",
                        ((mailbox, message_id, project_id, ref) for ref in references))
                    pending = True
            if pending:
                sends = db.execute("SELECT request_id,result,draft_internet_message_id FROM sends "
                    "WHERE mailbox=? AND project_id=? AND state='sent' ORDER BY rowid", (mailbox, project_id))
                self._match_pending_replies(db, mailbox, project_id, sends)
            latest = db.execute("SELECT MAX(revision) FROM messages WHERE mailbox=?", (mailbox,)).fetchone()[0]
            if latest and latest > after:
                db.execute("INSERT INTO correlation_cursor VALUES(?,?) ON CONFLICT(mailbox) DO UPDATE SET "
                    "revision=excluded.revision", (mailbox, latest))
