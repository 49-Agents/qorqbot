import base64
import json
import re
import time
import uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default

from ._message_shape import internet_message_id
from .fastmail import ProviderError, mime_content_digest
from .models import MAX_MESSAGE_BYTES, Outgoing, address, compact, digest_of
from .store import find, insert, now
from .verification import verify_approved_message

PROVIDER = "outlook-web"
BINDING, ITEMS, IMPORTS, ROUTING, ISSUES = ("outlook_collection_" + name
    for name in ("binding", "items", "imports", "routing", "issues"))
TABLES = {
    BINDING: """
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_address TEXT NOT NULL, account_ref TEXT NOT NULL,
        start_at TEXT NOT NULL, cursor TEXT, state TEXT NOT NULL, last_success_at TEXT, error TEXT, lease_token TEXT,
        lease_until REAL""",
    ITEMS: "native_id TEXT PRIMARY KEY, digest TEXT NOT NULL, removed INTEGER NOT NULL, observed_at TEXT NOT NULL",
    IMPORTS: """
        native_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, content_digest TEXT NOT NULL, project_id TEXT NOT NULL,
        mailbox TEXT NOT NULL, state TEXT NOT NULL, fastmail_id TEXT, fastmail_thread_id TEXT, native_thread_id TEXT,
        error TEXT, updated_at TEXT NOT NULL""",
    ROUTING: "native_id TEXT PRIMARY KEY, state TEXT NOT NULL, error TEXT, updated_at TEXT NOT NULL",
    ISSUES: "id TEXT PRIMARY KEY, native_id TEXT, code TEXT NOT NULL, observed_at TEXT NOT NULL",
}
# Absent in ledgers of the first release.
LATER_IMPORT_COLUMNS = {"content_variant": "INTEGER NOT NULL DEFAULT 0", "correlated_request_id": "TEXT",
    "original_content_digest": "TEXT"}
UNRESOLVED = "state IN ('pending','awaiting_confirmation','retry','uncertain')"
AWAITING = "outlook_routing_awaiting_confirmation"
LEASE_SECONDS = 300


def timestamp(value):
    """The instant in UTC, in the one form that compares as text."""
    if not isinstance(value, str):
        raise ProviderError("outlook_timestamp_missing")
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError
    except ValueError as exc:
        raise ProviderError("outlook_timestamp_invalid") from exc
    return instant.astimezone(timezone.utc).isoformat()


def threading_ids(mail):
    tokens = (token for key in ("Message-ID", "In-Reply-To", "References") for value in mail.get_all(key, [])
        for token in re.findall(r"<[^<>\s]+>", str(value)))
    return set(filter(None, map(internet_message_id, tokens)))


def parse(content):
    return BytesParser(policy=default).parsebytes(content)


def sole_message_id(mail):
    values = mail.get_all("Message-ID", [])
    return internet_message_id(str(values[0])) if len(values) == 1 else None


def mime_bytes(encoded):
    content = base64.b64decode(encoded, validate=True)
    if not 0 < len(content) <= MAX_MESSAGE_BYTES:
        raise ValueError("Message size is out of range")
    return content


def code_of(exc, other):
    return exc.code if isinstance(exc, ProviderError) else other


def update(db, table, values, **keys):
    """The number of changed rows; a key of None matches NULL."""
    return db.execute(f"UPDATE {table} SET {','.join(name + '=?' for name in values)} "
        f"WHERE {' AND '.join(name + ' IS ?' for name in keys)}", (*values.values(), *keys.values())).rowcount


class OutlookCollection:
    def __init__(self, store, *, account_address, start_at, capture, archive, fastmail, mailboxes, account_ref,
            retrieve=None, clock=now):
        """mailboxes is a sequence or a callable, which shows managed routes without a restart."""
        if archive is None or not account_ref:
            raise ValueError("Outlook collection requires private history and a registered account")
        self.store, self.capture, self.retrieve, self.archive = store, capture, retrieve, archive
        self.fastmail, self.mailboxes, self.account_ref, self.clock = fastmail, mailboxes, account_ref, clock
        self.account_address, self.start_at = address(account_address), timestamp(start_at)
        binding = {"account_address": self.account_address, "account_ref": account_ref, "start_at": self.start_at}
        with store.write_transaction() as db:
            for table, definition in TABLES.items():
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({definition})")
            db.execute(f"CREATE INDEX IF NOT EXISTS outlook_import_message ON {IMPORTS}(message_id)")
            present = {row["name"] for row in db.execute(f"PRAGMA table_info({IMPORTS})")}
            for column, definition in LATER_IMPORT_COLUMNS.items():
                if column not in present:
                    db.execute(f"ALTER TABLE {IMPORTS} ADD COLUMN {column} {definition}")
            prior = find(db, BINDING, singleton=1)
            if prior and binding.items() - prior.items():
                raise ValueError("Outlook account and original cutover cannot be reassigned")
            if prior is None and archive.external_binding(PROVIDER, self.account_address) is not None:
                raise ValueError("Outlook collector state is missing; recover its cursor without rebaselining")
            archive.external_binding(PROVIDER, self.account_address, self.start_at)
            if prior is None:
                insert(db, BINDING, {"singleton": 1, **binding, "state": "pending"})

    @property
    def mailboxes(self):
        return tuple(self._mailboxes()) if callable(self._mailboxes) else self._mailboxes

    @mailboxes.setter
    def mailboxes(self, value):
        self._mailboxes = value if callable(value) else tuple(value)

    def status(self):
        with self.store.connect() as db:
            row = db.execute(f"""SELECT state,last_success_at,error,(SELECT count(*) FROM (
                SELECT native_id FROM {ROUTING} WHERE {UNRESOLVED}
                UNION SELECT native_id FROM {IMPORTS} WHERE state IN ('importing','uncertain','retry'))) pending_imports,
                (SELECT count(*) FROM {ISSUES}) reported_issues FROM {BINDING}""").fetchone()
        return dict(row)

    def retry_routing(self, native_id, *, reason):
        """Queues an observed message again; its owner and content are checked anew."""
        if self.retrieve is None or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Routing retry requires retrieval and a bounded operator reason")
        with self.store.connect() as db:
            row = find(db, ROUTING, native_id=native_id)
        if row is None:
            raise ValueError("Routing retry requires an already observed native ID")
        self._archive(str(uuid.uuid4()), {"native_id": native_id, "reason": reason, "previous_state": row["state"],
            "previous_error": row["error"]}, "provider.routing_retry_requested")
        self._queue(native_id, "pending")

    def _archive(self, identity, snapshot, kind="provider.message", provenance=None):
        self.archive.external_observation(PROVIDER, self.account_address, identity, snapshot, kind=kind, provenance=provenance)

    def _queue(self, native_id, state, error=None):
        with self.store.connect() as db:
            update(db, ROUTING, {"state": state, "error": error, "updated_at": self.clock()}, native_id=native_id)

    def _issue(self, code, native_id):
        identity = digest_of(json.dumps([code, native_id]))
        with self.store.connect() as db:
            insert(db, ISSUES, {"id": identity, "native_id": native_id, "code": code, "observed_at": self.clock()},
                "INSERT OR IGNORE")
        self._archive(identity, {"code": code, "native_id": native_id}, "provider.routing_issue")

    def _hold(self, native_id, state, code):
        self._queue(native_id, state, code)
        self._issue(code, native_id)

    # Routing: the text of a message leaves the encrypted archive only for the project that provably owns the thread.

    def _owner(self, identities):
        """(mailbox, None) or (None, the reason why there is none)"""
        matches, pending = set(), False
        with self.store.connect() as db:
            for row in db.execute("SELECT project_id,mailbox,state,result,draft_internet_message_id FROM sends"):
                sent = internet_message_id(json.loads(row["result"]).get("internet_message_id")) in identities
                if row["state"] == "sent" and sent:
                    matches.add((row["project_id"], row["mailbox"]))
                elif row["state"] not in {"sent", "failed", "canceled", "cancelled"} and (
                        sent or internet_message_id(row["draft_internet_message_id"]) in identities):
                    pending = True
            if pending:  # Also for the same project: its own copy of the sent message may still be on the way.
                return None, AWAITING
            if len(matches) != 1:
                return None, "outlook_routing_conflicting_owners" if matches else "outlook_routing_no_confirmed_owner"
            [(project_id, ref)] = matches
            boxes = [box for box in self.mailboxes if (box.project_id, box.ref) == (project_id, ref)]
            if len(boxes) != 1:
                return None, "outlook_routing_mailbox_unavailable"
            bound = find(db, "mailbox_bindings", ref=ref)
        if not bound or (bound["project_id"], bound["folder_id"]) != (project_id, boxes[0].folder_id):
            return None, "outlook_routing_mailbox_binding_changed"
        return boxes[0], None

    def _route(self, item, content):
        native_id, mail = item["id"], parse(content)
        message_id = sole_message_id(mail)
        if not message_id:
            return self._hold(native_id, "private", "outlook_routing_message_id_missing")
        mailbox, error = self._owner(threading_ids(mail))
        if error:
            return self._hold(native_id, "awaiting_confirmation" if error == AWAITING else "private", error)
        source = {"message_id": message_id, "content_digest": mime_content_digest(content),
            "project_id": mailbox.project_id, "mailbox": mailbox.ref}
        with self.store.write_transaction() as db:
            prior = find(db, IMPORTS, native_id=native_id)
            if prior is None:
                thread = item.get("raw", {}).get("ConversationId")
                thread = thread.get("Id") if isinstance(thread, dict) else thread
                insert(db, IMPORTS, {"native_id": native_id, **source, "state": "pending",
                    "native_thread_id": thread if isinstance(thread, str) else None, "updated_at": self.clock()})
        if prior and source.items() - prior.items():
            return self._hold(native_id, "conflict", "outlook_import_source_changed")
        if prior and prior["state"] == "imported":
            return self._queue(native_id, "done")
        claimed = False
        try:
            if self._confirmed_original(native_id, source, mailbox, content, prior["state"] if prior else "pending"):
                return
            found = self.fastmail.find_observed_mime(mailbox, message_id, content)
            if not found:
                self._claim(native_id, source)
                claimed = True
                found = self.fastmail.import_observed_mime(mailbox, content, message_id=message_id,
                    received_at=timestamp(item["received_at"]) if item.get("received_at") else None,
                    is_read=item.get("is_read") is True)
            self._mapped(native_id, found)
        except ProviderError as exc:
            conflict = exc.code in {"outlook_import_conflicting_owner", "outlook_import_content_conflict",
                "outlook_import_lookup_ambiguous", "outlook_confirmed_original_invalid"}
            with self.store.connect() as db:
                begun = not claimed and find(db, IMPORTS, native_id=native_id)["state"] in {"importing", "uncertain", "imported"}
                update(db, IMPORTS, {"state": "conflict" if conflict else "uncertain" if exc.uncertain or begun else "retry",
                    "error": exc.code, "updated_at": self.clock()}, native_id=native_id)
            if not conflict:
                raise
            self._hold(native_id, "conflict", exc.code)

    def _claim(self, native_id, source):
        """Marks the one import of a message as begun. The native id changes when a message moves, so rows of the same
        Message-ID count too; an import with an unknown outcome is looked up again, never repeated."""
        with self.store.write_transaction() as db:
            related = [dict(row) for row in db.execute(f"SELECT * FROM {IMPORTS} WHERE message_id=?", (source["message_id"],))]
            if any(source.items() - row.items() for row in related):
                raise ProviderError("outlook_import_content_conflict")
            if (any(row["state"] in {"importing", "uncertain", "imported"} for row in related)
                    or not any(row["native_id"] == native_id and row["state"] in {"pending", "retry"} for row in related)):
                raise ProviderError("outlook_import_unconfirmed", uncertain=True)
            update(db, IMPORTS, {"state": "importing", "updated_at": self.clock()}, native_id=native_id)

    def _mapped(self, native_id, result, correlation=None):
        """Records the project's copy for every native id of this message."""
        with self.store.connect() as db:
            row = find(db, IMPORTS, native_id=native_id)
            if (not row or not isinstance(result, dict) or not result.get("id") or not result.get("conversationId")
                    or internet_message_id(result.get("internetMessageId")) != row["message_id"]):
                raise ProviderError("outlook_import_result_invalid", uncertain=True)
            source = {key: row[key] for key in ("message_id", "content_digest", "project_id", "mailbox")}
            proof = correlation or {}
            update(db, IMPORTS, {"state": "imported", "fastmail_id": result["id"], "fastmail_thread_id": result["conversationId"],
                "error": None, "updated_at": self.clock(), "content_variant": int(proof.get("content_variant", False)),
                "correlated_request_id": proof.get("request_id"),
                "original_content_digest": proof.get("original_content_digest")}, **source)
            for copy in db.execute(f"SELECT native_id FROM {IMPORTS} WHERE message_id=? AND content_digest=? AND project_id=? "
                    "AND mailbox=?", tuple(source.values())).fetchall():
                update(db, ROUTING, {"state": "done", "error": None, "updated_at": self.clock()}, native_id=copy["native_id"])

    def _confirmed_original(self, native_id, source, mailbox, content, previous_state):
        """Maps a received copy of mail that the project itself sent through Fastmail to the verified original; the
        received variant stays private. False when it is no such copy."""
        invalid = ProviderError("outlook_confirmed_original_invalid")
        message_id = source["message_id"]
        with self.store.connect() as db:
            sent = [(dict(row), json.loads(row["result"])) for row in
                db.execute("SELECT * FROM sends WHERE state='sent' AND transport='fastmail'")]
        sent = [(row, receipt) for row, receipt in sent if internet_message_id(receipt.get("internet_message_id")) == message_id]
        if not sent:
            return False
        if len(sent) != 1:
            raise invalid
        [(row, receipt)] = sent
        try:
            message = Outgoing.model_validate_json(row["payload"])
        except ValueError:
            raise invalid from None
        owner, identity = (mailbox.project_id, mailbox.ref), (receipt.get("message_id"), receipt.get("conversation_id"))
        if ((message.digest(), message.request_id) != (row["digest"], row["request_id"])
                or message.transport not in {None, "fastmail"} or (message.project_id, message.mailbox) != owner
                or (row["project_id"], row["mailbox"]) != owner
                or not all(isinstance(value, str) and value for value in identity)):
            raise invalid
        try:
            original, original_mime = self.fastmail.get_message_mime(mailbox, identity[0])
            if ((original.get("id"), original.get("conversationId")) != identity
                    or internet_message_id(original.get("internetMessageId")) != message_id):
                raise invalid
            verify_approved_message(self.fastmail, mailbox, message, original, is_draft=False)
        except ProviderError as exc:
            if exc.code in {"message_outside_project", "provider_draft_changed", "provider_reply_changed",
                    "provider_attachments_changed"}:
                raise invalid from exc
            raise
        original_digest = mime_content_digest(original_mime)
        correlation = {"native_id": native_id, "message_id": message_id, "request_id": message.request_id,
            "project_id": mailbox.project_id, "mailbox": mailbox.ref, "fastmail_id": identity[0],
            "fastmail_thread_id": identity[1], "approved_payload_digest": row["digest"],
            "native_content_digest": source["content_digest"], "original_content_digest": original_digest,
            "native_mime_sha256": digest_of(content), "original_mime_sha256": digest_of(original_mime),
            "content_variant": source["content_digest"] != original_digest, "previous_import_state": previous_state,
            "basis": "confirmed_fastmail_send_verified_against_approval", "native_content_imported": False}
        self._archive(native_id, correlation, "provider.message_correlation")
        self._mapped(native_id, original, correlation)
        return True

    # Collection

    def _eligible(self, item):
        if item.get("after_cutover") is True:
            return True
        dates = [timestamp(item[key]) for key in ("changed_at", "created_at", "received_at", "sent_at")
            if item.get(key) is not None]
        if dates:
            return max(dates) >= self.start_at
        if item.get("removed") is True:
            with self.store.connect() as db:
                if find(db, ITEMS, native_id=item["id"]):
                    return True
        raise ProviderError("outlook_cutover_evidence_missing")

    def _archive_item(self, item, provenance):
        """Archives an item before anything else may use it; returns (item, MIME bytes) when it is to be routed."""
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not 0 < len(item["id"]) <= 4096:
            raise ProviderError("outlook_item_invalid")
        if not self._eligible(item):
            return None
        native_id, raw, removed = item["id"], item.get("raw", {}), item.get("removed") is True
        if not isinstance(raw, dict):
            raise ProviderError("outlook_item_metadata_invalid")
        snapshot = dict(item)
        if not removed:
            try:
                content = mime_bytes(item["mime_base64"])
            except (KeyError, TypeError, ValueError):
                self._archive(native_id, {"id": native_id, "raw": raw, "unavailable": True,
                    "reason": "complete_mime_unavailable"}, provenance=provenance)
                raise ProviderError("outlook_complete_mime_unavailable") from None
            snapshot.update(mime_sha256=digest_of(content), mime_size=len(content))
        self._archive(native_id, snapshot, provenance=provenance)
        draft = raw.get("IsDraft") is True  # Its references do not prove that it was sent; a later update may.
        with self.store.connect() as db:
            insert(db, ITEMS, {"native_id": native_id, "digest": digest_of(compact(snapshot)), "removed": int(removed),
                "observed_at": self.clock()}, "INSERT OR REPLACE")
            if not removed:
                insert(db, ROUTING, {"native_id": native_id, "state": "private" if draft else "pending",
                    "error": "outlook_draft_only" if draft else None, "updated_at": self.clock()}, "INSERT OR REPLACE")
        if removed:
            self._queue(native_id, "private", "outlook_source_removed")
        if removed or draft:
            return None
        if item.get("is_sent") is True:
            sent_at = timestamp(item.get("sent_at"))
            if sent_at >= self.start_at:
                self.store.observe_external_send(self.account_ref, native_id, sole_message_id(parse(content)), sent_at)
        return item, content

    def _owned(self, token, values, **keys):
        """Saves collector state while this run still holds the lease."""
        with self.store.connect() as db:
            if update(db, BINDING, values, lease_token=token, **keys) != 1:
                raise ProviderError("outlook_collector_lease_changed")

    def _route_all(self, archived, token):
        for item, content in archived:
            self._owned(token, {"lease_until": time.time() + LEASE_SECONDS})
            try:
                self._route(item, content)
            except Exception as exc:  # One message must not stop the others.
                self._hold(item["id"], "retry", code_of(exc, "outlook_routing_failed"))

    def _retry(self, requested, token):
        missing = "outlook_routing_source_missing"
        try:
            items = self.retrieve(requested)
            found = [item.get("id") if isinstance(item, dict) else None for item in items] if isinstance(items, list) else [None]
            if len(set(found)) != len(found) or not set(found) <= set(requested):
                raise ProviderError("outlook_retrieve_response_invalid")
            archived = []
            for item in items:
                if value := self._archive_item(item, {"source": "routing_retry", "start_at": self.start_at}):
                    archived.append(value)
                elif item.get("removed") is True:
                    self._issue(missing, item["id"])
            for identity in set(requested) - set(found):
                self._hold(identity, "retry", missing)
            self._route_all(archived, token)
        except Exception as exc:
            for identity in requested:
                self._hold(identity, "retry", code_of(exc, "outlook_routing_retrieve_failed"))

    def _page(self, cursor):
        page = self.capture(cursor)
        if not isinstance(page, dict) or address(page.get("account_address")) != self.account_address:
            raise ProviderError("outlook_collection_account_changed")
        if timestamp(page.get("start_at")) != self.start_at:
            raise ProviderError("outlook_collection_cutover_changed")
        if page.get("gap"):
            self._archive("native_gap", {"cursor": cursor, "gap": page["gap"]}, "provider.native_gap")
            raise ProviderError("outlook_changes_gap")
        following = page.get("cursor")
        if (not isinstance(page.get("items"), list) or len(page["items"]) > 500 or type(page.get("complete")) is not bool
                or not isinstance(following, str) or not 0 < len(following) <= 1_000_000):
            raise ProviderError("outlook_capture_page_invalid")
        if following == cursor and not page["complete"]:
            raise ProviderError("outlook_cursor_did_not_advance")
        if "folders" in page:
            self._archive("folders", page["folders"], "provider.mailbox_catalog", {"cursor": cursor})
        return page

    def run(self):
        """Collects one page. The cursor moves once the page is archived; routing has its own queue and never holds it back."""
        token, native_id = str(uuid.uuid4()), None
        with self.store.write_transaction() as db:
            saved = find(db, BINDING, singleton=1)
            running = saved["lease_token"] and saved["lease_until"] > time.time()
            if not running:
                queued = [row["native_id"] for row in
                    db.execute(f"SELECT native_id FROM {ROUTING} WHERE {UNRESOLVED} ORDER BY updated_at,native_id LIMIT 10")]
                update(db, BINDING, {"lease_token": token, "lease_until": time.time() + LEASE_SECONDS, "state": "collecting"},
                    singleton=1)
        if running:
            return {**self.status(), "state": "running"}
        cursor = saved["cursor"]
        try:
            self._archive("configuration", {"start_at": self.start_at, "capture_scope": "account"},
                "provider.capture_configuration")
            page = self._page(cursor)
            archived, observed, complete = [], set(), page["complete"]
            for item in page["items"]:
                native_id = item.get("id") if isinstance(item, dict) else None
                archived.append(self._archive_item(item,
                    {"cursor": cursor, "next_cursor": page["cursor"], "start_at": self.start_at}))
                observed.add(native_id)
            self._owned(token, {"cursor": page["cursor"], "state": "synced" if complete else "partial", "error": None,
                **({"last_success_at": self.clock()} if complete else {})}, cursor=cursor)
            self._route_all(filter(None, archived), token)
            if self.retrieve is not None:
                with self.store.connect() as db:
                    active = {row["native_id"] for row in db.execute(f"SELECT native_id FROM {ROUTING} WHERE {UNRESOLVED}")}
                requested = [identity for identity in queued if identity in active - observed]
                for offset in range(0, len(requested), 2):  # Two messages of full size fit one answer of the bridge.
                    self._retry(requested[offset:offset + 2], token)
        except Exception as exc:
            code = code_of(exc, "outlook_collection_failed")
            with self.store.connect() as db:
                update(db, BINDING, {"state": "gap", "error": code}, lease_token=token)
            self.archive.external_gap(PROVIDER, self.account_address, cursor, code, status=getattr(exc, "status", None),
                message_id=native_id)
        finally:
            with self.store.connect() as db:
                update(db, BINDING, {"lease_token": None, "lease_until": None}, lease_token=token)
        return self.status()
