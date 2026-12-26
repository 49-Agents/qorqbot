import base64
import fcntl
import json
import re
import subprocess
import threading
from email.utils import getaddresses
from pathlib import Path

from ._message_shape import internet_message_id
from .fastmail import Fastmail, ProviderError
from .models import Outgoing, digest_of
from .outlook_collection import PROVIDER, OutlookCollection, mime_bytes, parse, sole_message_id, timestamp, update
from .store import day_before, find, insert, now
from .verification import recipients

SENDS = "outlook_web_sends"


def native_item(raw, *, is_sent):
    mime = raw.get("MimeContent", {})
    return {"id": raw.get("ItemId", {}).get("Id"),
        "raw": {**raw, "MimeContent": {key: value for key, value in mime.items() if key != "Value"}},
        "mime_base64": mime.get("Value"), "is_sent": is_sent, "is_read": raw.get("IsRead") is True,
        "sent_at": raw.get("DateTimeSent"), "received_at": raw.get("DateTimeReceived"),
        "created_at": raw.get("DateTimeCreated"), "changed_at": raw.get("LastModifiedTime"), "after_cutover": True}


def decode_message(raw):
    """(MIME bytes, parsed message)"""
    try:
        content = mime_bytes(raw["MimeContent"]["Value"])
        mail = parse(content)
        if mail.defects:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ProviderError("outlook_complete_mime_unavailable") from None
    return content, mail


def normalize(raw):
    """(message, attachment bytes by id); an attachment's id is its place in the walk through the MIME parts."""
    _, mail = decode_message(raw)
    body, attachments, files = mail.get_body(preferencelist=("plain", "html")), [], {}
    if body is None or body.get_content_type() != "text/plain":
        raise ProviderError("outlook_unapproved_body_part")
    for index, part in enumerate(mail.walk()):
        if part is body or part.is_multipart():
            continue
        name, placed = part.get_filename(), part.get_content_disposition()
        if placed != "attachment" and not name:
            raise ProviderError("outlook_unapproved_body_part")
        files[str(index)] = content = part.get_payload(decode=True) or b""
        attachments.append({"id": str(index), "name": name or "attachment", "contentType": part.get_content_type(),
            "size": len(content), "isInline": placed == "inline"})
    try:
        text = body.get_content()
    except (UnicodeError, LookupError):
        raise ProviderError("outlook_body_encoding_invalid") from None

    def values(header):
        return [str(value) for value in mail.get_all(header, [])]

    def people(header):
        return [{"emailAddress": {"address": email.lower(), "name": name}} for name, email in getaddresses(values(header))]

    def ids(header):
        return [identity for line in values(header) for identity in re.findall(r"<([^<>\s]+)>", line)]

    senders, requests = people("From"), values("X-Qorqut-Request")
    if len(senders) != 1 or len(values("Message-ID")) != 1 or len(requests) > 1:
        raise ProviderError("outlook_message_headers_invalid")
    result = {"id": raw.get("ItemId", {}).get("Id"), "conversationId": raw.get("ConversationId", {}).get("Id"),
        "subject": str(mail.get("Subject", "")), "from": senders[0], "toRecipients": people("To"),
        "ccRecipients": people("Cc"), "bccRecipients": people("Bcc"), "replyTo": people("Reply-To"),
        "body": {"contentType": "Text", "content": text}, "bodyTruncated": False,
        "requestId": requests[0] if requests else None, "isDraft": raw.get("IsDraft") is True,
        "isRead": raw.get("IsRead") is True, "hasAttachments": bool(attachments), "attachments": attachments,
        "internetMessageId": sole_message_id(mail), "references": ids("References"), "inReplyTo": ids("In-Reply-To"),
        "receivedDateTime": raw.get("DateTimeReceived"), "sentDateTime": raw.get("DateTimeSent"),
        "webLink": raw.get("WebClientReadFormQueryString")}
    if not (result["id"] and result["conversationId"] and result["internetMessageId"]):
        raise ProviderError("outlook_message_identifiers_missing")
    return result, files


class OutlookWeb:
    def __init__(self, config, *, store, history, fastmail, bridge=None):
        """bridge(command, args) stands in for the Node process."""
        if history is None:
            raise ValueError("Outlook requires private history")
        self.config, self.store, self.history, self.fastmail = config, store, history, fastmail
        self._bridge, self._lock = bridge or self._run_node, threading.RLock()
        self._cache = {}  # request id: (raw item, normalized message, attachment bytes by id)
        self._status = {"available": False, "error": None, "last_checked": None}
        with store.connect() as db:
            db.execute(f"""CREATE TABLE IF NOT EXISTS {SENDS} (
                request_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, mailbox TEXT NOT NULL,
                internet_message_id TEXT NOT NULL UNIQUE, draft_id TEXT, native_id TEXT, copy_state TEXT NOT NULL,
                fastmail_id TEXT, fastmail_thread_id TEXT)""")
        self.collector = OutlookCollection(store, account_address=config.address, start_at=config.start_at,
            account_ref=config.account_ref, capture=lambda cursor: self._call("capture", cursor=cursor),
            retrieve=self._retrieve, archive=history, fastmail=fastmail, mailboxes=lambda: fastmail.settings.mailboxes)

    def close(self):
        self._cache.clear()

    # Bridge

    def _call(self, command, **args):
        try:
            with self._lock:
                result = self._bridge(command, args)
        except ProviderError as exc:
            self._status = {"available": False, "error": exc.code, "last_checked": now()}
            raise
        self._status = {"available": True, "error": None, "last_checked": now()}
        return result

    def _run_node(self, command, args):
        writes = command in {"create", "send"}
        path = self.store.path.with_name(self.store.path.name + ".outlook.lock")
        with path.open("a+b") as lock:  # Other processes on this ledger and the watchdog wait for the same file.
            path.chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                process = subprocess.run(["node", str(Path(__file__).with_name("outlook_bridge.mjs"))], check=False,
                    input=json.dumps({"config": self.config.model_dump(), "command": command, "args": args}).encode(),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=self.config.timeout_seconds + 60)
            except (OSError, subprocess.TimeoutExpired):
                raise ProviderError("outlook_bridge_unavailable", uncertain=writes) from None
        try:
            answer = json.loads(process.stdout)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise ProviderError("outlook_bridge_response_invalid", uncertain=writes)
        if answer.get("ok") is not True:
            code = answer.get("error")
            known = isinstance(code, str) and re.fullmatch("outlook_[a-z_]{1,80}", code)
            raise ProviderError(code if known else "outlook_bridge_failed", uncertain=bool(answer.get("uncertain")))
        return answer.get("result")

    def _retrieve(self, identities):
        if len(identities) > 10:
            raise ProviderError("outlook_retrieve_limit")
        return self._call("retrieve", ids=identities)

    def status(self):
        return {**self._status, "collector": self.collector.status()}

    # History

    def _archive(self, identity, snapshot, **options):
        self.history.external_observation(PROVIDER, self.config.address, identity, snapshot, **options)

    def collect_history(self, archive):
        if archive is not self.history:
            raise ValueError("Outlook archive cannot be replaced")
        return self.collector.run()

    def refresh_quota(self):
        """Counts what the account sent elsewhere in the last 24 hours, also before the collection cutover."""
        since = day_before(now())
        page = self._call("quota", since=since)
        invalid = ProviderError("outlook_quota_response_invalid")
        if (not isinstance(page, dict) or page.get("complete") is not True or page.get("account_address") != self.config.address
                or timestamp(page.get("since")) != since or not isinstance(page.get("items"), list)):
            raise invalid
        observed = []
        for raw in page["items"]:
            try:
                native_id, sent_at = raw["ItemId"]["Id"], timestamp(raw["DateTimeSent"])
                message_id = internet_message_id(raw["InternetMessageId"])
                if (raw.get("IsDraft") is not False or not native_id or not message_id or sent_at < since
                        or raw["From"]["Mailbox"]["EmailAddress"].lower() != self.config.address or {"MimeContent", "Body"} & set(raw)):
                    raise invalid
            except (KeyError, TypeError, AttributeError):
                raise invalid from None
            observed.append((native_id, message_id, sent_at))
        self._archive(since, page, kind="provider.quota_observation",
            provenance={"scope": "sent_metadata_only", "rolling_hours": 24})
        for values in observed:
            self.store.observe_external_send(self.config.account_ref, *values)
        return {"observed": len(observed), "since": since}

    # Approved sends

    def _binding(self, mailbox, *, identity=None, request_id=None):
        """The saved send that a native item id or a request id belongs to, or None."""
        with self.store.connect() as db:
            if request_id:
                row = find(db, SENDS, request_id=request_id)
            else:
                row = db.execute(f"SELECT * FROM {SENDS} WHERE draft_id=? OR native_id=?", (identity, identity)).fetchone()
        if row and (row["project_id"], row["mailbox"]) != (mailbox.project_id, mailbox.ref):
            raise ProviderError("message_outside_project", status=404)
        return row

    def _approved(self, mailbox, message):
        row = self.store.send(message.request_id)
        if (row is None or (row["digest"], row["transport"], row["project_id"], row["mailbox"])
                != (message.digest(), "outlook_web", mailbox.project_id, mailbox.ref)
                or message.from_address != self.config.address):
            raise ProviderError("outlook_approved_send_missing")

    def _save(self, row, **values):
        with self.store.connect() as db:
            update(db, SENDS, values, request_id=row["request_id"])

    def _observe(self, raw, row, *, sent=False):
        """Proves that an item is the saved send, archives it and keeps its files for the reads that follow."""
        result, files = normalize(raw)
        # Exchange drops our request header when it sends; the Message-ID, made from the approval's digest, survives.
        known = {row["request_id"], None} if sent else {row["request_id"]}
        if (result["internetMessageId"] != row["internet_message_id"] or result["requestId"] not in known
                or result["from"]["emailAddress"]["address"] != self.config.address
                or raw.get("From", {}).get("Mailbox", {}).get("EmailAddress", "").lower() != self.config.address):
            raise ProviderError("outlook_message_identity_changed")
        if sent:
            self._check_sent(row, result, files)
        self._archive(result["id"], native_item(raw, is_sent=sent),
            provenance={key: row[key] for key in ("request_id", "project_id", "mailbox")})
        with self.store.connect() as db:
            db.execute(f"UPDATE {SENDS} SET native_id=?,draft_id=COALESCE(draft_id,?) WHERE request_id=?",
                (result["id"], result["id"] if result["isDraft"] else None, row["request_id"]))
        self._cache[row["request_id"]] = raw, result, files
        return result

    def _check_sent(self, row, result, files):
        saved = self.store.send(row["request_id"])
        if (saved is None or saved["transport"] != "outlook_web"
                or saved["state"] not in {"sending", "accepted", "uncertain", "sent"}):
            raise ProviderError("outlook_sent_approval_missing", uncertain=True)
        approved = Outgoing.model_validate_json(saved["payload"])

        def text(value):
            return value.replace("\r\n", "\n").rstrip("\n")

        # Exchange may put one folding tab in front of the subject.
        if (result["subject"] not in {approved.subject, "\t" + approved.subject}
                or text(result["body"]["content"]) != text(approved.body)
                or any(recipients(result, name) != sorted(values) for name, values in (("toRecipients", approved.to),
                    ("ccRecipients", approved.cc), ("bccRecipients", approved.bcc),
                    ("replyTo", [approved.reply_to] if approved.reply_to else [])))):
            raise ProviderError("outlook_sent_content_changed", uncertain=True)
        found = sorted((item["name"], item["contentType"], digest_of(files[item["id"]])) for item in result["attachments"])
        if found != sorted((item.filename, item.content_type, item.sha256) for item in approved.attachments):
            raise ProviderError("outlook_sent_attachments_changed", uncertain=True)

    def create_draft(self, mailbox, message):
        self._approved(mailbox, message)
        self.fastmail.folders()
        parent = self.fastmail.get_message(mailbox, message.reply_message_id) if message.reply_message_id else None
        content = Fastmail.mime(message, parent)
        message_id = str(parse(content)["Message-ID"])
        with self.store.connect() as db:
            insert(db, SENDS, {"request_id": message.request_id, "project_id": mailbox.project_id, "mailbox": mailbox.ref,
                "internet_message_id": message_id, "copy_state": "pending"}, "INSERT OR IGNORE")
        row = self._binding(mailbox, request_id=message.request_id)
        if row["internet_message_id"] != message_id:
            raise ProviderError("outlook_saved_message_changed")
        return self._observe(self._call("create", mime_base64=base64.b64encode(content).decode()), row)

    def find_draft(self, mailbox, request_id):
        row = self._binding(mailbox, request_id=request_id)
        if row is None:
            raise ProviderError("outlook_saved_message_missing")
        raw = self._call("find", internet_message_id=row["internet_message_id"])
        return self._observe(raw, row) if raw else None

    def _sent(self, row):
        """The verified item from Sent Items, or None while there is none."""
        raw = self._call("find", internet_message_id=row["internet_message_id"], sent_only=True)
        if raw is not None:
            if raw.get("IsDraft") is True or not raw.get("DateTimeSent"):
                raise ProviderError("outlook_sent_evidence_missing", uncertain=True)
            self._observe(raw, row, sent=True)
        return raw

    def get_message(self, mailbox, identity):
        """The native draft or, once it is sent, the project's copy in Fastmail, which this call makes when it is missing."""
        row = self._binding(mailbox, identity=identity)
        if row is None:
            return self.fastmail.get_message(mailbox, identity)
        try:
            raw = self._call("get", id=row["native_id"] or identity)
        except ProviderError as exc:
            if exc.code != "outlook_item_not_found":
                raise
            raw = self._call("find", internet_message_id=row["internet_message_id"])
            if raw is None:
                raise ProviderError("outlook_message_unconfirmed", uncertain=True) from None
        if raw.get("IsDraft") is True:
            return self._observe(raw, row)
        raw = self._sent(row)
        if raw is None:
            raise ProviderError("outlook_sent_evidence_missing", uncertain=True)
        return self._copy(mailbox, row, raw)

    def _copy(self, mailbox, row, raw):
        content, _ = decode_message(raw)
        try:
            found = self.fastmail.find_observed_mime(mailbox, row["internet_message_id"], content)
        except ProviderError as exc:
            # A recipient's own copy elsewhere in the account is not ours: it stays untouched and the project gets its own.
            if exc.code != "outlook_import_conflicting_owner":
                raise
            found = None
        if found is None:
            if row["copy_state"] in {"importing", "uncertain", "imported"}:
                raise ProviderError("outlook_import_unconfirmed", uncertain=True)
            self._save(row, copy_state="importing")
            try:
                found = self.fastmail.import_observed_mime(mailbox, content, message_id=row["internet_message_id"],
                    received_at=timestamp(raw["DateTimeSent"]), is_read=True)
            except ProviderError as exc:
                self._save(row, copy_state="uncertain" if exc.uncertain else "pending")
                raise
        if not found.get("id") or not found.get("conversationId"):
            raise ProviderError("outlook_import_result_invalid", uncertain=True)
        self._save(row, copy_state="imported", fastmail_id=found["id"], fastmail_thread_id=found["conversationId"])
        evidence = {"outlookMessageId": raw["ItemId"]["Id"], "outlookConversationId": raw.get("ConversationId", {}).get("Id"),
            "nativeInternetMessageId": row["internet_message_id"]}
        self._archive(row["request_id"], {"request_id": row["request_id"], "project_id": mailbox.project_id,
            "mailbox": mailbox.ref, "fastmail_message_id": found["id"], "fastmail_thread_id": found["conversationId"],
            **evidence}, kind="provider.project_copy")
        return {**found, **evidence}

    def attachments(self, mailbox, message_id):
        row = self._binding(mailbox, identity=message_id)
        if row is None:
            return self.fastmail.attachments(mailbox, message_id)
        if row["request_id"] not in self._cache:
            self.get_message(mailbox, message_id)
        return self._cache[row["request_id"]][1]["attachments"]

    def attachment(self, mailbox, message_id, attachment_id):
        row = self._binding(mailbox, identity=message_id)
        if row is None:
            return self.fastmail.attachment(mailbox, message_id, attachment_id)
        self.attachments(mailbox, message_id)
        content = self._cache[row["request_id"]][2].get(attachment_id)
        if content is None:
            raise ProviderError("attachment_outside_project", status=404)
        return content

    def send_draft(self, mailbox, draft_id, message):
        self._approved(mailbox, message)
        row, cached = self._binding(mailbox, identity=draft_id), self._cache.get(message.request_id)
        if row is None or row["request_id"] != message.request_id or cached is None:
            raise ProviderError("outlook_verified_draft_missing")
        raw = cached[0]
        result = self._call("send", id=draft_id, internet_message_id=row["internet_message_id"],
            change_key=raw["ItemId"].get("ChangeKey"), mime_sha256=digest_of(decode_message(raw)[0]), subject=message.subject)
        if not isinstance(result, dict) or result.get("accepted") is not True:
            raise ProviderError("outlook_submission_unconfirmed", uncertain=True)
        if result.get("provider_response") is not None:
            self._archive(message.request_id, result["provider_response"], kind="provider.submission_result")
        return {"id": "outlook-web:" + message.request_id, "undoStatus": "pending"}

    def submission(self, mailbox, draft_id, message):
        row = self._binding(mailbox, identity=draft_id)
        if row is None or row["request_id"] != message.request_id:
            raise ProviderError("outlook_saved_message_missing")
        raw = self._sent(row)
        return raw and {"id": "outlook-web:" + message.request_id, "undoStatus": "final",
            "sendAt": timestamp(raw["DateTimeSent"])}
