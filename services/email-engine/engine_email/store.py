import json
import os
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone

from ._message_shape import internet_message_id
from .models import compact

SHARED_ROLLING_LIMIT = 220
OPERATION_STATES = ("prepared", "completed", "failed", "uncertain")
TABLES = {
    "email_engine_metadata": "singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL",
    "managed_mailboxes": "ref TEXT PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL",
    "mailbox_setting_requests": "id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL",
    "mailbox_bindings": """
        ref TEXT PRIMARY KEY, folder_id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL, address TEXT,
        purpose TEXT NOT NULL DEFAULT 'project_mail', sender_ref TEXT,
        CHECK((purpose='project_mail' AND address IS NOT NULL AND sender_ref IS NULL)
            OR (purpose='outreach_archive' AND address IS NULL AND sender_ref IS NOT NULL))""",
    "outreach_routes": """
        route_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, project_id TEXT NOT NULL, sender_ref TEXT,
        mailbox_ref TEXT, purpose TEXT, folder_name TEXT, folder_id TEXT, folder_attempts INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL, generation INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('provisioning','ready','uncertain','failed','disabled')), blocker TEXT,
        revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(client_id, project_id)""",
    "outreach_route_requests": """
        request_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, digest TEXT NOT NULL, response TEXT NOT NULL""",
    "provider_binding": "singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_id TEXT NOT NULL",
    "outlook_provider_binding": """
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_ref TEXT NOT NULL, address TEXT NOT NULL""",
    "address_bindings": "address TEXT PRIMARY KEY, mailbox TEXT NOT NULL",
    "messages": """
        mailbox TEXT NOT NULL, id TEXT NOT NULL, folder TEXT NOT NULL, content TEXT NOT NULL,
        deleted INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL, PRIMARY KEY(mailbox,id)""",
    "folders": "mailbox TEXT NOT NULL, id TEXT NOT NULL, cursor TEXT, synced_at TEXT, error TEXT, PRIMARY KEY(mailbox,id)",
    "mailbox_sync": "mailbox TEXT PRIMARY KEY, state TEXT NOT NULL, synced_at TEXT, error TEXT",
    "sends": """
        request_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, mailbox TEXT NOT NULL, digest TEXT NOT NULL,
        payload TEXT NOT NULL, state TEXT NOT NULL, draft_id TEXT, result TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL""",
    "sender_bindings": "ref TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE, account_ref TEXT NOT NULL",
    "sender_reservations": """
        request_id TEXT PRIMARY KEY REFERENCES sends(request_id), account_ref TEXT NOT NULL, state TEXT NOT NULL,
        used_at TEXT NOT NULL""",
    "external_sender_sends": """
        account_ref TEXT NOT NULL, provider_id TEXT NOT NULL, internet_message_id TEXT NOT NULL,
        sent_at TEXT NOT NULL, PRIMARY KEY(account_ref,provider_id)""",
    "history_outbox": "event_id TEXT PRIMARY KEY, digest TEXT NOT NULL, envelope TEXT NOT NULL",
    "account_operations": """
        request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
        state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL""",
    "integration_intents": """
        client_id TEXT NOT NULL, intent_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
        payload_digest TEXT NOT NULL, workflow_owner TEXT NOT NULL, project_id TEXT NOT NULL, mailbox TEXT NOT NULL,
        category TEXT NOT NULL, campaign_id TEXT, enrollment_id TEXT, step_index INTEGER, manifest_digest TEXT,
        stop_contact_key TEXT NOT NULL, stop_project_id TEXT NOT NULL, correlation TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL, PRIMARY KEY(client_id, intent_id)""",
    "integration_stops": """
        contact_key TEXT NOT NULL, project_id TEXT NOT NULL, workflow_owner TEXT NOT NULL, reason TEXT NOT NULL,
        source_kind TEXT NOT NULL, source_id TEXT, created_at TEXT NOT NULL, PRIMARY KEY(contact_key, project_id)""",
    "integration_handoffs": """
        thread_or_message_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, client_id TEXT NOT NULL,
        source_owner TEXT NOT NULL, destination_owner TEXT NOT NULL, payload_digest TEXT NOT NULL,
        result TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(thread_or_message_id, idempotency_key)""",
    "integration_cancellations": """
        client_id TEXT NOT NULL, intent_id TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(client_id, intent_id)""",
    "message_correlations": """
        mailbox TEXT NOT NULL, message_id TEXT NOT NULL, is_sent_copy INTEGER NOT NULL, workflow_owner TEXT,
        intent_id TEXT, request_id TEXT, correlation TEXT, computed_at TEXT NOT NULL,
        PRIMARY KEY(mailbox, message_id)""",
    "correlation_cursor": "mailbox TEXT PRIMARY KEY, revision INTEGER NOT NULL",
    "pending_reply_references": """
        mailbox TEXT NOT NULL, message_id TEXT NOT NULL, project_id TEXT NOT NULL, internet_message_id TEXT NOT NULL,
        PRIMARY KEY(mailbox,message_id,internet_message_id)""",
    "arrivals": """
        seq INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, kind TEXT NOT NULL, address TEXT NOT NULL,
        message_id TEXT NOT NULL, thread_id TEXT, sender TEXT NOT NULL, subject TEXT NOT NULL, received_at TEXT,
        recorded_at TEXT NOT NULL, UNIQUE(account_id, message_id)""",
    "arrival_cursors": "account_id TEXT PRIMARY KEY, cursor TEXT NOT NULL, updated_at TEXT NOT NULL",
}
INDEXES = {
    "messages_revision": "messages(mailbox,revision)",
    "sender_quota": "sender_reservations(account_ref,state,used_at)",
    "integration_intents_request": "integration_intents(request_id)",
    "pending_reply_match": "pending_reply_references(mailbox,project_id,internet_message_id)",
    "arrivals_recorded": "arrivals(recorded_at)",
}


class HandoffTargetNotFound(ValueError):
    pass


class HandoffTargetForbidden(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def day_before(instant):
    return (datetime.fromisoformat(instant) - timedelta(hours=24)).isoformat()


def marks(values):
    return ",".join("?" * len(values))


def find(db, table, **keys):
    row = db.execute(f"SELECT * FROM {table} WHERE {' AND '.join(key + '=?' for key in keys)}", tuple(keys.values())).fetchone()
    return dict(row) if row else None


def insert(db, table, values, verb="INSERT"):
    return db.execute(f"{verb} INTO {table}({','.join(values)}) VALUES({marks(values)})", tuple(values.values()))


def receipt(row, *keys):
    """The named values of a row; one that is no column comes from its payload."""
    saved = {**json.loads(row["payload"]), **row, "result": json.loads(row["result"])}
    return {key: saved.get(key) for key in keys}


@contextmanager
def database(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


class Store:
    ARRIVAL_SENDER_LIMIT = 320
    ARRIVAL_SUBJECT_LIMIT = 998

    def __init__(self, path):
        self.path, self.history = path, None
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink():
            raise ValueError("Email database must not be a symlink")
        with self.write_transaction() as db:
            def columns(table):
                return [row["name"] for row in db.execute(f"PRAGMA table_info({table})")]

            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and "email_engine_metadata" not in tables:
                raise ValueError("Refusing to adopt an unrelated database")
            bindings, stops, handoffs = map(columns, ("mailbox_bindings", "integration_stops", "integration_handoffs"))
            if bindings and "folder_id" not in bindings:
                raise ValueError("Use a fresh Fastmail database; preserve the prior provider ledger separately")
            # Tables whose older shape needs a copy: each new column and the old one it is filled from.
            reshaped = {}
            if bindings and "purpose" not in bindings:
                reshaped["mailbox_bindings"] = {name: name for name in ("ref", "folder_id", "project_id", "address")}
            if stops[:1] == ["workflow_owner"]:  # The owner was once part of the key.
                reshaped["integration_stops"] = {name: name for name in stops}
            if "workflow_owner" in handoffs:  # One owner stood for the source and the destination.
                reshaped["integration_handoffs"] = {"source_owner": "workflow_owner", "destination_owner": "workflow_owner",
                    **{name: name for name in handoffs if name != "workflow_owner"}}
            for table in reshaped:
                db.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
            for table, definition in TABLES.items():
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({definition})")
            for index, target in INDEXES.items():
                db.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {target}")
            db.execute("INSERT OR IGNORE INTO email_engine_metadata VALUES(1,0)")
            for table, names in reshaped.items():
                db.execute(f"INSERT OR IGNORE INTO {table}({','.join(names)}) SELECT {','.join(names.values())} "
                    f"FROM {table}_old ORDER BY rowid")
                db.execute(f"DROP TABLE {table}_old")
            for name, kind in (("draft_internet_message_id", "TEXT"), ("transport",
                    "TEXT NOT NULL DEFAULT 'fastmail' CHECK(transport IN ('fastmail','outlook_web'))"))[::-1]:
                if name not in columns("sends"):
                    db.execute(f"ALTER TABLE sends ADD COLUMN {name} {kind}")
        os.chmod(path, 0o600)

    def connect(self):
        return database(self.path)

    def _connection(self, db):
        # A borrowed connection is not entered: leaving it would end the caller's transaction.
        return self.connect() if db is None else nullcontext(db)

    @contextmanager
    def write_transaction(self, db=None):
        """Joins the transaction of db, or opens one that holds the write lock from its first read."""
        with self._connection(db) as connection:
            if db is None:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _find(self, table, db=None, **keys):
        with self._connection(db) as db:
            return find(db, table, **keys)

    @staticmethod
    def revision(db):
        return db.execute("UPDATE email_engine_metadata SET revision=revision+1 RETURNING revision").fetchone()[0]

    def _history(self, db, request_id, kind):
        if self.history is not None:
            row = find(db, "sends", request_id=request_id)
            row.update(payload=json.loads(row["payload"]), result=json.loads(row["result"]))
            db.execute("INSERT INTO history_outbox VALUES(?,?,?)", self.history.seal(f"engine:{uuid.uuid4()}", kind, row))

    def flush_history(self):
        while self.history is not None:
            with self.connect() as db:
                record = db.execute("SELECT * FROM history_outbox LIMIT 1").fetchone()
            if record is None:
                return
            # The append is durable and idempotent, so a crash before the deletion only repeats it.
            self.history.append_sealed(tuple(record))
            with self.connect() as db:
                db.execute("DELETE FROM history_outbox WHERE event_id=?", (record[0],))

    def bind_senders(self, senders):
        with self.write_transaction() as db:
            for sender in senders:
                values = (sender.ref, sender.address, sender.account_ref)
                old = db.execute("SELECT * FROM sender_bindings WHERE ref=? OR address=?", values[:2]).fetchall()
                if old and [tuple(row) for row in old] != [values]:
                    raise ValueError("Shared sender identity and account cannot be reassigned")
                db.execute("INSERT OR IGNORE INTO sender_bindings VALUES(?,?,?)", values)
                db.execute("""INSERT OR IGNORE INTO sender_reservations
                    SELECT request_id,?,CASE state WHEN 'sent' THEN 'sent' ELSE 'reserved' END,updated_at FROM sends
                    WHERE state NOT IN ('failed','canceled','queued') AND json_extract(payload,'$.from_address')=?""",
                    (sender.account_ref, sender.address))

    def _bind_once(self, table, message, *values):
        with self.write_transaction() as db:
            old = db.execute(f"SELECT * FROM {table}").fetchone()
            if old and tuple(old)[1:] != values:
                raise ValueError(message)
            db.execute(f"INSERT OR IGNORE INTO {table} VALUES(1,{marks(values)})", values)

    def bind_provider(self, account_id):
        self._bind_once("provider_binding", "Fastmail account identity cannot be reassigned", account_id)

    def bind_outlook_provider(self, config):
        self._bind_once("outlook_provider_binding", "Outlook account identity cannot be reassigned",
            config.account_ref, config.address)

    def bound_account_id(self):
        return (self._find("provider_binding", singleton=1) or {}).get("account_id")

    def bind_mailboxes(self, mailboxes):
        with self.write_transaction() as db:
            return self.bind_mailboxes_in(db, mailboxes)

    @staticmethod
    def bind_mailboxes_in(db, mailboxes):
        changed = False
        for box in mailboxes:
            values = {name: getattr(box, name) for name in
                ("ref", "folder_id", "project_id", "address", "purpose", "sender_ref")}
            old = db.execute("SELECT * FROM mailbox_bindings WHERE ref=? OR folder_id=?", (box.ref, box.folder_id)).fetchall()
            if old and [dict(row) for row in old] != [values]:
                raise ValueError("Existing mailbox identity or ownership cannot be reassigned")
            if not old:
                changed = True
                insert(db, "mailbox_bindings", values)
            for address in box.owned_addresses():
                prior = find(db, "address_bindings", address=address)
                if prior and prior["mailbox"] != box.ref:
                    raise ValueError("Existing address ownership cannot be reassigned")
                db.execute("INSERT OR IGNORE INTO address_bindings VALUES(?,?)", (address, box.ref))
        return changed

    # Mailbox cache

    def sync_page(self, mailbox, folder, items, cursor, *, complete):
        with self.write_transaction() as db:
            for item in items:
                prior = find(db, "messages", mailbox=mailbox, id=item["id"])
                deleted = "@removed" in item
                # After a move the old folder may report the removal later than the new one the message.
                if deleted and (prior is None or prior["folder"] != folder):
                    continue
                known = json.loads(prior["content"]) if prior and not prior["deleted"] else {}
                content = compact({"id": item["id"]} if deleted else {**known, **item})
                if prior and (prior["folder"], prior["content"], prior["deleted"]) == (folder, content, deleted):
                    continue
                db.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?)",
                    (mailbox, item["id"], folder, content, int(deleted), self.revision(db)))
            db.execute("""INSERT INTO folders VALUES(?,?,?,?,NULL) ON CONFLICT DO UPDATE SET
                cursor=excluded.cursor,synced_at=COALESCE(excluded.synced_at,synced_at),error=NULL""",
                (mailbox, folder, cursor, now() if complete else None))

    def folder(self, mailbox, folder):
        return self._find("folders", mailbox=mailbox, id=folder)

    def reset_folder(self, mailbox, folder):
        with self.write_transaction() as db:
            for (identity,) in db.execute("SELECT id FROM messages WHERE mailbox=? AND folder=? AND deleted=0",
                    (mailbox, folder)).fetchall():
                db.execute("UPDATE messages SET deleted=1,content=?,revision=? WHERE mailbox=? AND id=?",
                    (json.dumps({"id": identity}), self.revision(db), mailbox, identity))
            db.execute("UPDATE folders SET cursor=NULL,synced_at=NULL,error='resync_required' WHERE mailbox=? AND id=?",
                (mailbox, folder))

    def mailbox_status(self, mailbox, state, error=None):
        with self.connect() as db:
            db.execute("""INSERT INTO mailbox_sync VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET
                state=excluded.state,synced_at=COALESCE(excluded.synced_at,synced_at),error=excluded.error""",
                (mailbox, state, now() if state == "synced" else None, error))

    def sync_status(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM mailbox_sync ORDER BY mailbox")]

    def messages(self, mailbox, *, after=0, limit=100, exclude_sent_copies=False, correlated_owner=None):
        """One page by revision; the cursor also moves past the rows the filters leave out."""
        with self.connect() as db:
            rows = db.execute("""SELECT m.revision,m.deleted,m.content,c.is_sent_copy,c.workflow_owner,c.intent_id,
                c.request_id,c.correlation FROM messages m
                LEFT JOIN message_correlations c ON c.mailbox=m.mailbox AND c.message_id=m.id
                WHERE m.mailbox=? AND m.revision>? ORDER BY m.revision LIMIT ?""", (mailbox, after, limit)).fetchall()
        items = []
        for row in rows:
            owner, copy = row["workflow_owner"], bool(row["is_sent_copy"])
            if exclude_sent_copies and copy or correlated_owner is not None and owner != correlated_owner:
                continue
            item = {"mailbox": mailbox, "revision": row["revision"], "deleted": bool(row["deleted"]),
                "message": json.loads(row["content"]), "is_sent_copy": copy}
            if owner:
                item["correlation"] = {"workflow_owner": owner, "intent_id": row["intent_id"],
                    "request_id": row["request_id"], **json.loads(row["correlation"] or "{}")}
            items.append(item)
        return {"items": items, "cursor": rows[-1]["revision"] if rows else after}

    def message(self, mailbox, identity):
        row = self._find("messages", mailbox=mailbox, id=identity, deleted=0)
        return json.loads(row["content"]) if row else None

    # Sends and quotas

    def begin_send(self, message, *, queued=False, db=None):
        digest = message.digest()
        with self.write_transaction(db) as db:
            row = self.send(message.request_id, db=db)
            if row:
                if row["digest"] != digest:
                    raise ValueError("Request ID already belongs to different content")
                return row, False
            insert(db, "sends", {"request_id": message.request_id, "project_id": message.project_id,
                "mailbox": message.mailbox, "digest": digest, "payload": message.model_dump_json(),
                "state": "queued" if queued else "creating", "updated_at": now(),
                "transport": message.transport or "fastmail"})
            self._history(db, message.request_id, "send.prepared")
            return self.send(message.request_id, db=db), True

    @staticmethod
    def quota_usage(db, cutoff, account_ref=None):
        """The reservations that count since cutoff, and the observed provider sends that none of them explains."""
        scope, params = "", (cutoff,)
        if account_ref is not None:
            scope, params = " AND account_ref=?", (cutoff, account_ref)
        used = db.execute("""SELECT r.*,s.draft_id,s.draft_internet_message_id,s.result FROM sender_reservations r
            LEFT JOIN sends s ON s.request_id=r.request_id AND s.transport='outlook_web'
            WHERE (r.state='reserved' OR (r.state='sent' AND r.used_at>?))""" + scope, params).fetchall()
        native, internet = set(), set()
        for row in used:
            result = json.loads(row["result"] or "{}")
            native.update((row["account_ref"], value) for value in (row["draft_id"], result.get("outlook_message_id")))
            internet.update((row["account_ref"], (value or "").strip("<> ")) for value in (row["draft_internet_message_id"],
                result.get("internet_message_id"), result.get("native_internet_message_id")))
        observed = []
        for row in db.execute(f"SELECT * FROM external_sender_sends WHERE sent_at>?{scope} ORDER BY sent_at DESC", params):
            account, message_id = row["account_ref"], row["internet_message_id"]
            if (account, row["provider_id"]) in native or message_id and (account, message_id) in internet:
                continue
            observed.append(row)
            internet.add((account, message_id))
        return used, observed

    @staticmethod
    def quota_retry(used, observed, limit):
        """When enough sends leave the 24-hour window for one more, or None while reservations alone fill it."""
        times = [row["used_at"] for row in used if row["state"] == "sent"] + [row["sent_at"] for row in observed]
        releases = sorted(datetime.fromisoformat(value) + timedelta(hours=24) for value in times)
        needed = len(used) + len(observed) - limit + 1
        return releases[needed - 1].isoformat() if len(releases) >= needed else None

    def shared_quota(self):
        instant = now()
        with self.connect() as db:
            db.execute("BEGIN")
            used, observed = self.quota_usage(db, day_before(instant))
            queued = db.execute("SELECT COUNT(*) FROM sends WHERE state='queued' "
                "AND json_extract(payload,'$.sender_ref') IS NOT NULL").fetchone()[0]
        count = len(used) + len(observed)
        return {"limit": SHARED_ROLLING_LIMIT, "window_hours": 24, "scope": "all_shared_senders", "used": count,
            "reserved": sum(row["state"] == "reserved" for row in used), "observed_external": len(observed),
            "remaining": max(0, SHARED_ROLLING_LIMIT - count), "queued": queued, "as_of": instant,
            "external_usage": "last_observed"}

    def reserve(self, request_id, sender):
        """Claims capacity once per send, of the account and of all shared senders; returns (granted, row)."""
        instant = now()
        with self.write_transaction() as db:
            row = self.send(request_id, db=db)
            if row["state"] not in {"queued", "creating", "draft"}:
                return False, row
            # A stop may have been recorded while the caller waited for the provider.
            if stopped := self._cancel_stopped(db, row):
                return False, stopped
            held = find(db, "sender_reservations", request_id=request_id)
            if held and (held["account_ref"], held["state"]) != (sender.account_ref, "reserved"):
                raise ValueError("Invalid sender reservation")
            for account, limit, reason in ((None, SHARED_ROLLING_LIMIT, "shared_sender_quota"),
                    (sender.account_ref, sender.rolling_limit, "sender_quota")):
                used, observed = self.quota_usage(db, day_before(instant), account)
                limit += bool(held)
                if len(used) + len(observed) >= limit:
                    db.execute("UPDATE sends SET result=?,updated_at=? WHERE request_id=?", (json.dumps({"reason": reason,
                        "retry_at": self.quota_retry(used, observed, limit)}), instant, request_id))
                    return False, self.send(request_id, db=db)
            if held:
                return True, row
            db.execute("INSERT INTO sender_reservations VALUES(?,?,'reserved',?)", (request_id, sender.account_ref, instant))
            db.execute("UPDATE sends SET state=CASE state WHEN 'queued' THEN 'creating' ELSE state END,result='{}',"
                "updated_at=? WHERE request_id=?", (instant, request_id))
            self._history(db, request_id, "send.reserved")
            return True, self.send(request_id, db=db)

    def observe_external_send(self, account_ref, provider_id, internet_message_id, sent_at):
        instant = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
        if instant.tzinfo is None or not account_ref or not provider_id:
            raise ValueError("Observed send requires account, provider ID and timezone")
        message_id = (internet_message_id or "").strip("<> ")
        with self.write_transaction() as db:
            prior = find(db, "external_sender_sends", account_ref=account_ref, provider_id=provider_id)
            known = prior["internet_message_id"] if prior else ""
            if known and message_id and known != message_id:
                raise ValueError("Observed provider message identity cannot be reassigned")
            db.execute("INSERT INTO external_sender_sends VALUES(?,?,?,?) ON CONFLICT DO UPDATE "
                "SET internet_message_id=excluded.internet_message_id",
                (account_ref, provider_id, message_id or known, instant.astimezone(timezone.utc).isoformat()))

    def cancel_queued(self, request_id, mailbox):
        with self.write_transaction() as db:
            row = self.send(request_id, db=db)
            if row is None or (row["mailbox"], row["project_id"]) != (mailbox.ref, mailbox.project_id):
                raise ValueError("Send not found")
            return self.cancel_send_if_queued(request_id, db=db)

    def cancel_send_if_queued(self, request_id, *, reason="owner_canceled", missing_ok=False, db=None):
        """The caller has checked who owns the send; a send past the queue is returned unchanged."""
        with self.write_transaction(db) as db:
            row = self.send(request_id, db=db)
            if row is None and not missing_ok:
                raise ValueError("Send not found")
            if row and row["state"] == "queued":
                db.execute("UPDATE sends SET state='canceled',result=?,updated_at=? WHERE request_id=?",
                    (json.dumps({"reason": reason, "not_sent": True}), now(), request_id))
                self._history(db, request_id, "send.canceled")
                row = self.send(request_id, db=db)
            return row

    def save_send(self, request_id, state, *, draft_id=None, draft_internet_message_id=None, result=None, db=None):
        with self.write_transaction(db) as db:
            db.execute("UPDATE sends SET state=?,draft_id=COALESCE(?,draft_id),draft_internet_message_id="
                "COALESCE(draft_internet_message_id,?),result=?,updated_at=? WHERE request_id=?",
                (state, draft_id, draft_internet_message_id, json.dumps(result or {}), now(), request_id))
            if state in {"failed", "canceled"}:
                db.execute("UPDATE sender_reservations SET state='released' WHERE request_id=?", (request_id,))
            elif state == "sent":
                db.execute("UPDATE sender_reservations SET state='sent',used_at=? WHERE request_id=? AND state='reserved'",
                    (now(), request_id))
            self._history(db, request_id, "send." + state)
            row = self.send(request_id, db=db)
            if state == "sent" and row:
                self._match_replies(db, row["mailbox"], row["project_id"], [row])
            return row

    def send(self, request_id, *, db=None):
        return self._find("sends", db, request_id=request_id)

    def pending_sends(self, *, due_only=False, as_of=None):
        due, params = "", ()
        if due_only:  # Filtered before the limit, so that delayed rows cannot crowd out due ones.
            due = """ AND (json_type(result,'$.reconciliation.next_check_at') IS NOT 'text'
                OR json_extract(result,'$.reconciliation.next_check_at')<=?)"""
            params = (as_of or now(),)
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM sends WHERE state IN ('queued','creating','draft',"
                f"'sending','accepted','uncertain'){due} ORDER BY updated_at LIMIT 100", params)]

    @staticmethod
    def receipt(row):
        return receipt(row, "request_id", "project_id", "mailbox", "sender_ref", "transport", "state", "draft_id",
            "updated_at", "result")

    # Account operations

    def begin_account_operation(self, request_id, digest, action, payload):
        with self.write_transaction() as db:
            row = find(db, "account_operations", request_id=request_id)
            if row and row["digest"] != digest:
                raise ValueError("Request ID already belongs to different account content")
            if not row:
                insert(db, "account_operations", {"request_id": request_id, "digest": digest, "action": action,
                    "payload": payload, "state": "prepared", "updated_at": now()})
            return row or find(db, "account_operations", request_id=request_id), not row

    def save_account_operation(self, request_id, state, *, result=None):
        return self.save_account_operation_if_state(request_id, OPERATION_STATES, state, result=result)

    def save_account_operation_if_state(self, request_id, states, state, *, result=None):
        states = tuple(states)
        if state not in OPERATION_STATES:
            raise ValueError("Invalid account operation state")
        if not states:
            raise ValueError("At least one expected state is required")
        with self.write_transaction() as db:
            db.execute("UPDATE account_operations SET state=?,result=?,updated_at=? WHERE request_id=? "
                f"AND state IN ({marks(states)})", (state, json.dumps(result or {}, sort_keys=True), now(), request_id, *states))
            row = find(db, "account_operations", request_id=request_id)
            if row is None:
                raise ValueError("Account operation not found")
            return row

    def account_operation(self, request_id):
        return self._find("account_operations", request_id=request_id)

    @staticmethod
    def account_receipt(row):
        return receipt(row, "request_id", "account_id", "digest", "action", "state", "updated_at", "result")

    # Arrivals

    def arrival_cursor(self, account_id):
        return (self._find("arrival_cursors", account_id=account_id) or {}).get("cursor")

    def record_arrivals(self, account_id, kind, address, cursor, items, *, recorded_at=None):
        """Saves the items together with the cursor they lead to; returns how many were new."""
        stamp, inserted = recorded_at or now(), 0
        with self.write_transaction() as db:
            for item in items:
                inserted += insert(db, "arrivals", {"account_id": account_id, "kind": kind, "address": address,
                    "message_id": item["message_id"], "thread_id": item.get("thread_id"),
                    "sender": item["sender"][:self.ARRIVAL_SENDER_LIMIT],
                    "subject": item["subject"][:self.ARRIVAL_SUBJECT_LIMIT], "received_at": item.get("received_at"),
                    "recorded_at": stamp}, "INSERT OR IGNORE").rowcount
            db.execute("INSERT OR REPLACE INTO arrival_cursors VALUES(?,?,?)", (account_id, cursor, stamp))
        return inserted

    def forget_arrival_cursor(self, account_id):
        with self.connect() as db:
            return db.execute("DELETE FROM arrival_cursors WHERE account_id=?", (account_id,)).rowcount > 0

    def arrivals_after(self, after, limit):
        """Oldest first; latest is the highest number ever given out, which pruning does not lower."""
        with self.connect() as db:
            rows = db.execute("SELECT seq,account_id,kind,address,message_id,thread_id,sender,subject,received_at "
                "FROM arrivals WHERE seq>? ORDER BY seq LIMIT ?", (after, limit)).fetchall()
            latest = find(db, "sqlite_sequence", name="arrivals")
        return {"items": [dict(row) for row in rows], "latest": latest["seq"] if latest else 0}

    def prune_arrivals(self, older_than):
        with self.connect() as db:
            return db.execute("DELETE FROM arrivals WHERE recorded_at<?", (older_than,)).rowcount

    # Integration intents, stops, handoffs and reply correlation

    def begin_integration_intent(self, *, client_id, intent_id, request_id, payload_digest, workflow_owner, project_id,
            mailbox, category, stop_contact_key, stop_project_id, correlation=None, campaign_id=None,
            enrollment_id=None, step_index=None, manifest_digest=None, db=None):
        with self.write_transaction(db) as db:
            if row := self.integration_intent(client_id, intent_id, db=db):
                return row, False
            insert(db, "integration_intents", {"client_id": client_id, "intent_id": intent_id, "request_id": request_id,
                "payload_digest": payload_digest, "workflow_owner": workflow_owner, "project_id": project_id,
                "mailbox": mailbox, "category": category, "campaign_id": campaign_id, "enrollment_id": enrollment_id,
                "step_index": step_index, "manifest_digest": manifest_digest, "stop_contact_key": stop_contact_key,
                "stop_project_id": stop_project_id, "correlation": json.dumps(correlation or {}, sort_keys=True),
                "created_at": now()})
            return self.integration_intent(client_id, intent_id, db=db), True

    def integration_intent(self, client_id, intent_id, *, db=None):
        return self._find("integration_intents", db, client_id=client_id, intent_id=intent_id)

    def integration_intent_by_request(self, request_id):
        return self._find("integration_intents", request_id=request_id)

    def record_cancellation_tombstone(self, client_id, intent_id, *, db=None):
        with self.write_transaction(db) as db:
            db.execute("INSERT OR IGNORE INTO integration_cancellations VALUES(?,?,?)", (client_id, intent_id, now()))
            return self.cancellation_tombstone(client_id, intent_id, db=db)

    def cancellation_tombstone(self, client_id, intent_id, *, db=None):
        return self._find("integration_cancellations", db, client_id=client_id, intent_id=intent_id)

    @staticmethod
    def _stop(db, workflow_owner, contact_key, project_id, reason, source_kind, source_id):
        insert(db, "integration_stops", {"contact_key": contact_key, "project_id": project_id,
            "workflow_owner": workflow_owner, "reason": reason, "source_kind": source_kind, "source_id": source_id,
            "created_at": now()}, "INSERT OR IGNORE")

    def record_stop(self, workflow_owner, contact_key, project_id, *, reason, source_kind, source_id=None):
        with self.write_transaction() as db:
            self._stop(db, workflow_owner, contact_key, project_id, reason, source_kind, source_id)
            return find(db, "integration_stops", contact_key=contact_key, project_id=project_id)

    def stop_exists(self, contact_key, project_id, *, db=None):
        return self._find("integration_stops", db, contact_key=contact_key, project_id=project_id) is not None

    @staticmethod
    def _cold_label(db, row):
        """The (owner, contact, project, intent_id) of a cold-outreach send, from its intent or its own payload."""
        if intent := find(db, "integration_intents", request_id=row["request_id"]):
            return tuple(intent[key] for key in ("workflow_owner", "stop_contact_key", "stop_project_id", "intent_id")
                ) if intent["category"] == "cold_outreach" else None
        try:
            payload = json.loads(row["payload"])
            label = payload["workflow_owner"], payload["stop_key"]["contact_key"], payload["stop_key"]["project_id"]
        except (TypeError, ValueError, KeyError):
            return None
        return (*label, None) if payload.get("category") == "cold_outreach" and all(label) else None

    def _cancel_stopped(self, db, row):
        label = self._cold_label(db, row)
        if label is None or not self.stop_exists(*label[1:3], db=db):
            return None
        return self.save_send(row["request_id"], "canceled", db=db, result={"reason": "stop_guard", "not_sent": True,
            "workflow_owner": label[0], **({"intent_id": label[3]} if label[3] is not None else {})})

    def guard_dispatch(self, row, *, final=False):
        """A receipt when dispatch must halt, else None. Only the live dispatcher about to submit passes final=True:
        any other 'sending' row may already have reached the provider."""
        with self.write_transaction() as db:
            current = self.send(row["request_id"], db=db)
            allowed = {"sending"} if final else {"queued", "creating", "draft"}
            if current["state"] == row["state"] and current["state"] in allowed:
                current = self._cancel_stopped(db, current)
            return self.receipt(current) if current else None

    def begin_handoff(self, thread_or_message_id, idempotency_key, *, client_id, source_owner, destination_owner,
            payload_digest, result, mailboxes=(), project_ids=()):
        """A first request must come from the owner of the thread, or repeat a transfer this client already made."""
        key = {"thread_or_message_id": thread_or_message_id, "idempotency_key": idempotency_key}
        with self.write_transaction() as db:
            if row := find(db, "integration_handoffs", **key):
                return row, False
            replies = f"message_id=? AND workflow_owner IS NOT NULL AND mailbox IN ({marks(mailboxes)})"
            rows = db.execute(f"SELECT * FROM message_correlations WHERE {replies}", (thread_or_message_id, *mailboxes)).fetchall()
            owners = {row["workflow_owner"] for row in rows}
            if not rows:
                raise HandoffTargetNotFound("Thread is not yet correlated to a cold-outreach reply")
            if owners == {source_owner}:
                for row in rows:
                    intent = find(db, "integration_intents", request_id=row["request_id"])
                    if intent and (intent["client_id"] != client_id or intent["mailbox"] not in mailboxes):
                        raise HandoffTargetForbidden("Thread's originating intent belongs to a different client")
                    if intent and project_ids and intent["project_id"] not in project_ids:
                        raise HandoffTargetForbidden("Thread's originating intent is outside this client's projects")
                if destination_owner != source_owner:
                    for (mailbox,) in db.execute(f"UPDATE message_correlations SET workflow_owner=? WHERE {replies} "
                            "RETURNING mailbox", (destination_owner, thread_or_message_id, *mailboxes)).fetchall():
                        self._touch(db, mailbox, thread_or_message_id)
            else:
                prior = owners == {destination_owner} and db.execute("""SELECT result FROM integration_handoffs WHERE
                    thread_or_message_id=? AND client_id=? AND destination_owner=? ORDER BY created_at LIMIT 1""",
                    (thread_or_message_id, client_id, destination_owner)).fetchone()
                if not prior:
                    raise HandoffTargetForbidden("Thread is owned by a different workflow owner")
                result = {**json.loads(prior["result"]), "already_transferred": True}
            insert(db, "integration_handoffs", {**key, "client_id": client_id, "source_owner": source_owner,
                "destination_owner": destination_owner, "payload_digest": payload_digest,
                "result": json.dumps(result, sort_keys=True), "created_at": now()})
            return find(db, "integration_handoffs", **key), True

    def _touch(self, db, mailbox, message_id):
        # A reader whose cursor already passed the message gets it again with its new correlation.
        db.execute("UPDATE messages SET revision=? WHERE mailbox=? AND id=?", (self.revision(db), mailbox, message_id))

    @staticmethod
    def _references(content):
        """The messages this one answers; none for a copy of our own send."""
        if content.get("requestId"):
            return set()
        return {internet_message_id(value) for key in ("inReplyTo", "references") for value in content.get(key) or []} - {None}

    def _match_replies(self, db, mailbox, project_id, sends):
        """Correlates waiting replies with sent rows: replies by revision, and for each reply sends in the given order."""
        matches = []  # Ids alone: a mailbox of message bodies is never held in memory.
        for sent in sends:
            identity = (internet_message_id(json.loads(sent["result"]).get("internet_message_id"))
                or internet_message_id(sent["draft_internet_message_id"]))
            if identity:
                matches += [(*row, identity, sent["request_id"]) for row in db.execute("""SELECT m.revision,m.id
                    FROM pending_reply_references p JOIN messages m ON m.mailbox=p.mailbox AND m.id=p.message_id
                    JOIN message_correlations c ON c.mailbox=p.mailbox AND c.message_id=p.message_id
                    WHERE p.mailbox=? AND p.project_id=? AND p.internet_message_id=? AND m.deleted=0
                    AND c.is_sent_copy=0 AND c.workflow_owner IS NULL""", (mailbox, project_id, identity))]
        done = set()
        for revision, message_id, identity, request_id in sorted(matches, key=lambda match: match[0]):
            if message_id in done:
                continue
            label = self._cold_label(db, self.send(request_id, db=db))
            # The message may have changed since its references were indexed.
            content = find(db, "messages", mailbox=mailbox, id=message_id)["content"] if label else "{}"
            if identity not in self._references(json.loads(content)):
                continue
            done.add(message_id)
            owner, contact, project, intent_id = label
            db.execute("UPDATE message_correlations SET workflow_owner=?,intent_id=?,request_id=?,correlation=?,"
                "computed_at=? WHERE mailbox=? AND message_id=?", (owner, intent_id, request_id, json.dumps(
                {"matched_internet_message_id": identity, "sent_request_id": request_id}), now(), mailbox, message_id))
            self._stop(db, owner, contact, project, "reply_detected", "reply", message_id)
            db.execute("DELETE FROM pending_reply_references WHERE mailbox=? AND message_id=?", (mailbox, message_id))
            self._touch(db, mailbox, message_id)

    def correlate_replies(self, mailbox, project_id, *, recover=False):
        """Indexes the references of new messages and matches them with confirmed sends. recover=True starts over from
        the first message; an owned reply and a copy of our own send are final either way."""
        with self.write_transaction() as db:
            after = (find(db, "correlation_cursor", mailbox=mailbox) or {"revision": 0})["revision"]
            pending = False
            for row in db.execute("""SELECT m.id,m.deleted,m.content,c.message_id known FROM messages m
                    LEFT JOIN message_correlations c ON c.mailbox=m.mailbox AND c.message_id=m.id
                    WHERE m.mailbox=? AND m.revision>? AND c.workflow_owner IS NULL AND COALESCE(c.is_sent_copy,0)=0
                    ORDER BY m.revision""", (mailbox, 0 if recover else after)):
                message = (mailbox, row["id"])
                if row["known"]:
                    db.execute("DELETE FROM pending_reply_references WHERE mailbox=? AND message_id=?", message)
                if row["deleted"]:
                    continue
                content = json.loads(row["content"])
                copy = bool(content.get("requestId"))
                if not row["known"]:
                    db.execute("INSERT INTO message_correlations VALUES(?,?,?,NULL,NULL,NULL,NULL,?)", (*message, copy, now()))
                elif copy:
                    db.execute("UPDATE message_correlations SET is_sent_copy=1,computed_at=? WHERE mailbox=? AND message_id=?",
                        (now(), *message))
                for reference in self._references(content):
                    pending = True
                    db.execute("INSERT INTO pending_reply_references VALUES(?,?,?,?)", (*message, project_id, reference))
            if pending:
                self._match_replies(db, mailbox, project_id, db.execute("""SELECT request_id,result,
                    draft_internet_message_id FROM sends WHERE mailbox=? AND project_id=? AND state='sent' ORDER BY rowid""",
                    (mailbox, project_id)))
            latest = db.execute("SELECT MAX(revision) FROM messages WHERE mailbox=?", (mailbox,)).fetchone()[0]
            if latest and latest > after:
                db.execute("INSERT OR REPLACE INTO correlation_cursor VALUES(?,?)", (mailbox, latest))
