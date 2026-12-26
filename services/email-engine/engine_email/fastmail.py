import base64
import json
import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP, default
from email.utils import formataddr, formatdate, getaddresses
from urllib.parse import quote, urlsplit

import httpx

from ._message_shape import REQUEST_HEADER, internet_message_id, normalize_message
from .models import MAX_ATTACHMENT_BYTES, MAX_MESSAGE_BYTES, Attachment, compact, digest_of

CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"
VACATION = "urn:ietf:params:jmap:vacationresponse"
MASKED_EMAIL = "https://www.fastmail.com/dev/maskedemail"
SESSION = "https://api.fastmail.com/jmap/session"
SUMMARY_FIELDS = ["id", "threadId", "mailboxIds", "keywords", "subject", "from", "to", "cc", "bcc", "replyTo",
    "receivedAt", "sentAt"]
FIELDS = ["id", "threadId", "mailboxIds", "keywords", "messageId", "inReplyTo", "references", "from", "to", "cc", "bcc",
    "replyTo", "subject", "sentAt", "receivedAt", "hasAttachment", "textBody", "htmlBody", "bodyValues", "attachments",
    REQUEST_HEADER]
HISTORY_FIELDS = [*FIELDS[:-1], "blobId", "size", "headers", "sender", "preview", "bodyStructure"]
HISTORY_BODY_FIELDS = ["partId", "blobId", "size", "name", "type", "charset", "disposition", "cid", "language", "location",
    "headers"]
# An unfolded limit of 998 keeps long message ids whole instead of encoding them.
PROJECT_POLICY = SMTP.clone(max_line_length=998)
ACCOUNT_POLICY = PROJECT_POLICY.clone(cte_type="7bit")


def mime_content_digest(content):
    """Equal for two copies of one message: transport headers, Bcc and folding differ between them and are left out."""
    mail = BytesParser(policy=default).parsebytes(content)
    headers = {key: [str(value).strip() for value in mail.get_all(key, [])]
        for key in ("message-id", "in-reply-to", "references")}
    # Outlook may leave one folding character in front of the subject.
    headers["subject"] = [re.sub(r"\A[\t ]", "", str(value)) for value in mail.get_all("subject", [])]
    for key in ("from", "to", "cc", "reply-to"):
        headers[key] = sorted((name, email.lower()) for name, email in getaddresses(mail.get_all(key, [])))
    parts = []
    for part in mail.walk():
        if not part.is_multipart():
            body = part.get_payload(decode=True) or b""
            if part.get_content_maintype() == "text":
                body = body.replace(b"\r\n", b"\n")
            parts.append([part.get_content_type(), part.get_filename(), part.get_content_disposition(),
                str(part.get("content-id", "")), digest_of(body)])
    return digest_of(compact([headers, parts]))


def one_line(value, limit=300):
    if not isinstance(value, str):
        return None
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())[:limit] or None


def provider_detail(data, kind=None):
    if not isinstance(data, dict):
        return None
    properties = data.get("properties")
    names = [one_line(item, 60) for item in properties[:10]] if isinstance(properties, list) else []
    detail = {"type": one_line(kind or data.get("type"), 120),
        "description": one_line(data.get("description") or data.get("detail") or data.get("title")),
        "properties": [name for name in names if name]}
    return {key: value for key, value in detail.items() if value} or None


def json_object(data):
    try:
        value = json.loads(data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def retry_seconds(response):
    value = response.headers.get("Retry-After", "")
    return min(int(value), 3600) if value.isdigit() else None


def own_address(value):
    """The address in lower case; None for anything else, a wildcard identity such as *@example.com included."""
    return value.strip().lower() if isinstance(value, str) and "@" in value and not value.startswith("*") else None


def canonical_text(value):
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def is_list(value, kind=str):
    return isinstance(value, list) and all(isinstance(item, kind) for item in value)


def is_catalog(value):
    return is_list(value, dict) and is_list([item.get("id") for item in value])


def valid_changes(result, since, *kinds):
    newer = result.get("newState")
    return (result.get("oldState") == since and isinstance(newer, str) and newer and type(result.get("hasMoreChanges")) is bool
        and all(is_list(result.get(kind)) for kind in kinds))


def lowered(items):
    return [item.get("email", "").lower() for item in items or []]


class ProviderError(Exception):
    def __init__(self, code, *, status=None, uncertain=False, retry_after=None, detail=None):
        """uncertain: the write may have taken effect. detail goes to the private receipt only."""
        super().__init__(code)
        self.code, self.status, self.uncertain = code, status, uncertain
        self.retry_after, self.detail = retry_after, detail


def jmap_utc_date(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError
        return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ProviderError("invalid_import_received_at") from exc


def build_mime(policy, item, body, attachments, headers):
    """headers may replace the ones taken from item; None leaves a header out, an empty text writes it empty."""
    mail = EmailMessage(policy=policy)
    mail["From"] = formataddr((item.from_name, item.from_address))
    recipients = {key: ", ".join(values) or None for key, values in (("To", item.to), ("Cc", item.cc), ("Bcc", item.bcc))}
    for key, value in {**recipients, "Subject": item.subject, **headers}.items():
        if value is not None:
            mail[key] = value
    mail.set_content(body)
    for name, content_type, content in attachments:
        main, sub = content_type.split("/", 1)
        mail.add_attachment(content, maintype=main, subtype=sub, filename=name)
    return mail.as_bytes()


def account_message_id(account_id, request_id, address):
    """Stable for an account and a request, so that a repeat names the same message."""
    digest = digest_of(f"{account_id}\0{request_id}")[:40]
    identity = internet_message_id(f"qorqut.account.{digest}@{address.rsplit('@', 1)[1]}")
    if identity is None:
        raise ProviderError("account_message_id_invalid", status=400)
    return identity


class AccountComposer:
    """Account mail exactly as approved, for any provider. Beside clock, normalize and account_identities a provider has
    _open(message), which returns the JMAP Email object and a function that reads the bytes of one of its attachments."""

    def _composed(self, action):
        """The approved (body, attachments), with the forwarded message quoted and its files added."""
        body, attachments = action.body, []
        if action.forward_message_id:
            parent, read = self._open(action.forward_message_id)
            values = parent.get("bodyValues") or {}
            for part in parent.get("textBody") or parent.get("htmlBody") or []:
                value = values.get(part.get("partId")) if isinstance(part, dict) else None
                if not isinstance(value, dict) or value.get("isTruncated") or value.get("isEncodingProblem"):
                    raise ProviderError("account_source_body_truncated", status=409)
            source = self.normalize(parent)
            body += ("\n\n---------- Forwarded message ----------\n"
                f"From: {source['from']['emailAddress']['address']}\nSubject: {source['subject']}\n\n{source['body']['content']}")
            for part in parent.get("attachments") or []:
                content_type = part.get("type") or "application/octet-stream"
                if not isinstance(part.get("blobId"), str) or "/" not in content_type:
                    raise ProviderError("account_source_attachment_invalid", status=409)
                content = read(part)
                if part.get("size") not in {None, len(content)}:
                    raise ProviderError("account_source_attachment_changed", status=409)
                attachments.append({"name": part.get("name") or "attachment", "type": content_type, "content": content,
                    "sha256": digest_of(content)})
        attachments += [{"name": item.filename, "type": item.content_type, "content": item.content(), "sha256": item.sha256}
            for item in action.attachments]
        if sum(len(item["content"]) for item in attachments) > MAX_ATTACHMENT_BYTES:
            raise ProviderError("account_attachments_too_large", status=413)
        return body, attachments

    def account_mime(self, action, body, attachments, *, message_id, in_reply_to=None, references=()):
        """The message as 7-bit bytes, read back and compared with the approval before anyone may upload them."""
        sent_at = self.clock()
        content = build_mime(ACCOUNT_POLICY, action, body, [(item["name"], item["type"], item["content"]) for item in attachments],
            {"To": ", ".join(action.to), "Date": sent_at, "Message-ID": message_id, "X-Qorqut-Request": action.request_id,
                "In-Reply-To": in_reply_to or None,
                "References": " ".join([*references, in_reply_to]) if in_reply_to else None})
        if problem := self._mime_problem(content, action, body, attachments, message_id, sent_at):
            raise ProviderError("account_mime_invalid", status=400, detail={"description": problem})
        return content

    @staticmethod
    def _mime_problem(content, action, body, attachments, message_id, sent_at):
        if re.search(rb"(?<!\r)\n|\r(?!\n)", content):
            return "bare CR or LF line ending"
        if not content.isascii() or b"\0" in content:
            return "non-ASCII or NUL octet"
        if max(map(len, content.split(b"\r\n"))) > 998:
            return "line longer than 998 octets"
        mail = BytesParser(policy=SMTP).parsebytes(content)

        def people(key):
            return mail[key].addresses if mail[key] is not None else ()

        if ([(item.addr_spec.lower(), item.display_name) for item in people("From")]
                != [(action.from_address.lower(), action.from_name)]):
            return "sender differs from the approved sender"
        for key, approved in (("To", action.to), ("Cc", action.cc), ("Bcc", action.bcc)):
            if [item.addr_spec.lower() for item in people(key)] != [value.lower() for value in approved]:
                return key.lower() + " recipients differ from the approved recipients"
        if str(mail["Subject"]) != action.subject:
            return "subject differs from the approved subject"
        if (str(mail["Message-ID"]), str(mail["X-Qorqut-Request"])) != (message_id, action.request_id):
            return "request correlation headers differ"
        date = mail["Date"].datetime if mail["Date"] is not None else None
        if date is None or date.utcoffset() is None or date != sent_at.replace(microsecond=0):
            return "Date is missing, naive or inconsistent"
        text = mail.get_body(preferencelist=("plain",))
        if text is None or canonical_text(text.get_content()) != canonical_text(body):
            return "body differs from the approved body"
        found = [(part.get_filename(), part.get_content_type(), digest_of(part.get_payload(decode=True) or b""))
            for part in mail.iter_attachments()]
        if found != [(item["name"], item["type"].lower(), item["sha256"]) for item in attachments]:
            return "attachments differ from the approved attachments"

    def _sender_identity(self, action):
        if action.identity_id:
            return self._submission_identity(action.identity_id, action)
        matches = [item for item in self.account_identities() if item.get("email", "").lower() == action.from_address.lower()]
        return self._usable(matches[0] if len(matches) == 1 else None)

    def _submission_identity(self, identity_id, action):
        return self._usable(next((item for item in self.account_identities() if item.get("id") == identity_id
            and (action is None or item.get("email", "").lower() == action.from_address.lower())), None))

    @staticmethod
    def _usable(identity):
        if identity is None or identity.get("bcc") or identity.get("replyTo"):
            raise ProviderError("account_sender_identity_denied", status=403)
        return identity

    @staticmethod
    def _reply_headers(parent):
        if not parent.get("messageId"):
            raise ProviderError("account_source_missing_message_id", status=409)
        in_reply_to = internet_message_id(parent["messageId"][0])
        if in_reply_to is None:
            raise ProviderError("account_source_invalid_message_id", status=409)
        return {"in_reply_to": in_reply_to,
            "references": list(filter(None, map(internet_message_id, parent.get("references") or [])))}

    def _text_matches(self, raw, action, body):
        sender = (raw.get("from") or [{}])[0]
        return ((sender.get("email", "").lower(), sender.get("name") or "") == (action.from_address.lower(), action.from_name)
            and all(lowered(raw.get(key)) == [value.lower() for value in getattr(action, key)] for key in ("to", "cc", "bcc"))
            and raw.get("subject", "") == action.subject
            and canonical_text(self.normalize(raw)["body"]["content"]) == canonical_text(body))


class Fastmail(AccountComposer):
    ARRIVAL_PAGE = 100
    ARRIVAL_MAX_PAGES = 20
    ARRIVAL_FIELDS = ["id", "threadId", "mailboxIds", "keywords", "from", "subject", "receivedAt"]
    account_mime = AccountComposer.account_mime  # The external contract names it on this class.

    def __init__(self, settings, *, client=None, clock=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.timeout, follow_redirects=False, trust_env=False)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._session = None

    def close(self):
        self.client.close()

    # Transport

    @staticmethod
    def validate_url(url):
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if (parsed.scheme == "https" and parsed.port in {None, 443}
                    and not (parsed.username or parsed.password or parsed.fragment)
                    and (host == "api.fastmail.com" or host.endswith((".api.fastmail.com", ".fastmailusercontent.com")))):
                return url
            raise ValueError
        except (TypeError, ValueError) as exc:
            raise ProviderError("invalid_fastmail_url") from exc

    def request(self, method, url, *, body=None, content=None, content_type=None, binary=False, write=False):
        self.validate_url(url)
        headers = {"Authorization": "Bearer " + self.settings.api_token}
        if content_type:
            headers["Content-Type"] = content_type
        data = bytearray()
        try:
            with self.client.stream(method, url, headers=headers, json=body, content=content) as response:
                for chunk in response.iter_bytes():
                    data += chunk
                    if len(data) > 2 * MAX_MESSAGE_BYTES:
                        raise ProviderError("fastmail_response_too_large", uncertain=write)
        except httpx.HTTPError as exc:
            raise ProviderError("fastmail_connection_failed", uncertain=write) from exc
        status = response.status_code
        if status not in {200, 201}:
            raise ProviderError("fastmail_request_failed", status=status, uncertain=write and status >= 500,
                retry_after=retry_seconds(response),
                detail=provider_detail(json_object(data)) if len(data) <= 16 * 1024 else None)
        if binary:
            return bytes(data)
        result = json_object(data)
        if result is None:
            raise ProviderError("invalid_fastmail_response", uncertain=write)
        return result

    def session(self):
        if self._session is None:
            data = self.request("GET", SESSION)
            account = self.settings.account_id or data.get("primaryAccounts", {}).get(MAIL)
            available = data.get("accounts", {}).get(account, {})
            if (not account or available.get("isReadOnly") or not {CORE, MAIL, SUBMISSION} <= set(data.get("capabilities", {}))
                    or not {MAIL, SUBMISSION} <= set(available.get("accountCapabilities", {}))):
                raise ProviderError("fastmail_mail_and_send_access_required")
            for key in ("apiUrl", "uploadUrl", "downloadUrl"):
                self.validate_url(data.get(key))
            self._session = {**data, "accountId": account}
        return self._session

    @property
    def account_id(self):
        return self.session()["accountId"]

    def call(self, method, arguments=None, *, write=False, using=None):
        session = self.session()
        response = self.request("POST", session["apiUrl"], write=write, body={"using": using or [CORE, MAIL, SUBMISSION],
            "methodCalls": [[method, {**(arguments or {}), "accountId": session["accountId"]}, "request"]]})
        for entry in response.get("methodResponses", []):
            if isinstance(entry, list) and len(entry) == 3 and entry[2] == "request":
                name, data, _ = entry
                if name == "error":
                    self.raise_error(data, uncertain=write)
                if name == method and isinstance(data, dict) and data.get("accountId") == session["accountId"]:
                    return data
        raise ProviderError("invalid_jmap_response", uncertain=write)

    @staticmethod
    def raise_error(data, *, uncertain=False):
        kind = data.get("type") if isinstance(data, dict) else None
        if not isinstance(kind, str) or not re.fullmatch("[A-Za-z]{1,60}", kind):
            kind = "unknown"
        unclear = kind in {"serverFail", "unknown"}
        raise ProviderError("jmap_" + kind, uncertain=uncertain and unclear, detail=provider_detail(data, kind),
            status=None if unclear else {"rateLimit": 429, "cannotCalculateChanges": 410}.get(kind, 400))

    def created(self, result):
        value = (result.get("created") or {}).get("prepared")
        if isinstance(value, dict) and value.get("id"):
            return value
        if error := (result.get("notCreated") or {}).get("prepared"):
            self.raise_error(error, uncertain=True)
        raise ProviderError("missing_jmap_created_id", uncertain=True)

    def _change(self, method, kind, value, expected_state=None, **options):
        result = self.call(method, {kind: value, **({"ifInState": expected_state} if expected_state else {})}, write=True, **options)
        refused = {"create": "notCreated", "update": "notUpdated", "destroy": "notDestroyed"}[kind]
        return {"provider": result, **({"partial": True} if result.get(refused) else {})}

    def _matching_ids(self, method, condition, ambiguous, **error):
        """The ids as the server lists them; a total above one is the ambiguous error."""
        result = self.call(method, {"filter": condition, "limit": 2, "calculateTotal": True})
        if result.get("total", 0) > 1:
            raise ProviderError(ambiguous, **error)
        return result.get("ids") or []

    def _upload(self, content):
        url = self.session()["uploadUrl"].replace("{accountId}", quote(self.account_id, safe=""))
        return self.request("POST", url, content=content, content_type="message/rfc822", write=True)

    def download_blob(self, blob_id):
        url = self.session()["downloadUrl"]
        for name, value in (("accountId", self.account_id), ("blobId", blob_id), ("name", "attachment"),
                ("type", "application/octet-stream")):
            url = url.replace("{" + name + "}", quote(value, safe=""))
        return self.request("GET", url, binary=True)

    # The whole account

    def account_folder_catalog(self):
        result = self.call("Mailbox/get", {"ids": None,
            "properties": ["id", "name", "parentId", "role", "sortOrder", "isSubscribed", "myRights"]})
        folders = result.get("list")
        if result.get("notFound") or not is_catalog(folders):
            raise ProviderError("invalid_account_folder_catalog")
        return {"state": result.get("state"), "folders": folders}

    def account_folders(self):
        return self.account_folder_catalog()["folders"]

    def account_identities(self):
        values = self.call("Identity/get").get("list")
        if not is_catalog(values):
            raise ProviderError("invalid_account_identity_catalog")
        return [{key: item.get(key) for key in ("id", "name", "email", "replyTo", "bcc")} for item in values]

    def account_search(self, params, *, limit=50, position=0):
        names = {"q": "text", "from": "from", "to": "to", "subject": "subject", "in_mailbox": "inMailbox",
            "has_keyword": "hasKeyword", "before": "before", "after": "after"}
        conditions = []
        for key, value in params.items():
            if key == "correspondent":
                conditions += self._correspondent(value)
            elif key in names:
                conditions.append({names[key]: value})
        result = self.call("Email/query", {"filter": conditions[0] if len(conditions) == 1 else
            {"operator": "AND", "conditions": conditions}, "sort": [{"property": "receivedAt", "isAscending": False}],
            "position": position, "limit": limit, "calculateTotal": True})
        if not isinstance(result.get("ids"), list) or type(result.get("total")) is not int:
            raise ProviderError("invalid_account_search_response")
        return {"ids": result["ids"], "position": result.get("position", position), "total": result["total"],
            "query_state": result.get("queryState")}

    def _correspondent(self, address):
        """Mail ``address`` sent, or mail this account sent with it in To, Cc or Bcc, without drafts, trash and spam."""
        folders = self.account_folders()
        sent = next((item["id"] for item in folders if item.get("role") == "sent"), None)
        either = {"from": address}
        if sent is not None:
            either = {"operator": "OR", "conditions": [either, {"operator": "AND", "conditions": [{"inMailbox": sent},
                {"operator": "OR", "conditions": [{field: address} for field in ("to", "cc", "bcc")]}]}]}
        unwanted = [item["id"] for item in folders if item.get("role") in {"drafts", "trash", "junk"}]
        return [either, {"inMailboxOtherThan": unwanted}, {"notKeyword": "$draft"}]

    @staticmethod
    def _named(result, identity, missing):
        values = result.get("list", [])
        if len(values) != 1 or values[0].get("id") != identity:
            raise ProviderError(missing, status=404)
        return values[0]

    def account_thread(self, identity, *, limit=50, position=0):
        if not isinstance(identity, str) or not identity or not 1 <= limit <= 100 or position < 0:
            raise ProviderError("invalid_account_thread_page", status=400)
        thread = self._named(self.call("Thread/get", {"ids": [identity], "properties": ["id", "emailIds"]}), identity,
            "account_thread_not_found")
        ids = thread.get("emailIds")
        if not is_list(ids):
            raise ProviderError("invalid_account_thread_response")
        return {**thread, "emailIds": ids[position:position + limit], "position": position, "total": len(ids),
            "has_more": position + limit < len(ids)}

    def _account_email(self, identity, properties=None):
        args = {"properties": properties} if properties else {"properties": [*FIELDS, "blobId"],
            "fetchAllBodyValues": True, "maxBodyValueBytes": 128 * 1024}
        result = self.call("Email/get", {"ids": [identity], **args})
        return self._named(result, identity, "account_message_not_found"), result.get("state")

    def account_message(self, identity, *, body=True):
        if not isinstance(identity, str) or not identity:
            raise ProviderError("invalid_account_message_id", status=400)
        raw, state = self._account_email(identity, None if body else SUMMARY_FIELDS)
        return {"message": self.normalize(raw), "expected_state": state}

    def account_raw(self, identity, *, metadata=False):
        return self._account_email(identity, ["id", "mailboxIds", "keywords", "attachments"] if metadata else None)[0]

    def account_attachment(self, identity, attachment_id):
        raw = self.account_raw(identity, metadata=True)
        if not any(item.get("blobId") == attachment_id for item in raw.get("attachments", [])):
            raise ProviderError("account_attachment_not_found", status=404)
        return self.download_blob(attachment_id)

    def _account_folder(self, folder_id):
        for item in self.account_folders():
            if item["id"] == folder_id:
                return item
        raise ProviderError("account_folder_not_found", status=404)

    def _role_folder(self, role, missing):
        for item in self.account_folders():
            if item.get("role") == role:
                return item["id"]
        raise ProviderError(missing, status=503)

    def _filing(self, raw, destination):
        if not self._account_folder(destination).get("myRights", {}).get("mayAddItems"):
            raise ProviderError("account_folder_write_denied", status=403)
        return {**{"mailboxIds/" + folder: None for folder in raw.get("mailboxIds") or {}}, "mailboxIds/" + destination: True}

    @staticmethod
    def _flags(**flags):
        return {f"keywords/${name}": bool(value) or None for name, value in flags.items() if value is not None}

    def account_update_message(self, identity, action, *, expected_state=None):
        raw = self.account_raw(identity, metadata=True)
        updates = {**{"keywords/" + keyword: True for keyword in action.add_keywords},
            **{"keywords/" + keyword: None for keyword in action.remove_keywords},
            **self._flags(seen=action.seen, flagged=action.flagged, answered=action.answered)}
        destination = action.move_to_folder_id
        if action.trash or action.restore:
            destination = self._role_folder("trash" if action.trash else "inbox", "account_destination_folder_missing")
        if destination:
            updates.update(self._filing(raw, destination))
        return {"message_id": identity, **self._change("Email/set", "update", {identity: updates}, expected_state)}

    def account_delete_message(self, identity, *, expected_state=None):
        return {"message_id": identity, **self._change("Email/set", "destroy", [identity], expected_state)}

    def account_create_folder(self, name, *, parent_id=None):
        change = self._change("Mailbox/set", "create", {"prepared": {"name": name, **({"parentId": parent_id} if parent_id else {})}})
        return {"folder": self.created(change["provider"]), **change}

    def account_rename_folder(self, folder_id, name, *, expected_state=None, protected=()):
        self._account_folder(folder_id)
        if folder_id in protected:
            raise ProviderError("account_protected_folder", status=409)
        return {"folder_id": folder_id, "name": name,
            **self._change("Mailbox/set", "update", {folder_id: {"name": name}}, expected_state)}

    def account_delete_folder(self, folder_id, *, expected_state=None, protected=()):
        if self._account_folder(folder_id).get("role") or folder_id in protected:
            raise ProviderError("account_protected_folder", status=409)
        return {"folder_id": folder_id, **self._change("Mailbox/set", "destroy", [folder_id], expected_state)}

    def vacation_available(self):
        session = self.session()
        account = session.get("accounts", {}).get(session["accountId"], {})
        return VACATION in session.get("capabilities", {}) and VACATION in account.get("accountCapabilities", {})

    def account_set_vacation(self, value):
        if not self.vacation_available():
            raise ProviderError("account_vacation_unavailable", status=501)
        if not isinstance(value, dict) or set(value) - {"id", "isEnabled", "fromDate", "toDate", "subject", "textBody"}:
            raise ProviderError("invalid_vacation_fields", status=400)
        return self._change("VacationResponse/set", "update", {"singleton": value}, using=[CORE, VACATION])

    def masked_email_available(self):
        return MASKED_EMAIL in self.session().get("capabilities", {})

    def account_set_masked_email(self, value):
        if not self.masked_email_available():
            raise ProviderError("account_masked_email_unavailable", status=501)
        if (not isinstance(value, dict) or not value.get("id")
                or set(value) - {"id", "state", "description", "forDomain", "url", "emailPrefix"}):
            raise ProviderError("invalid_masked_email_fields", status=400)
        return self._change("MaskedEmail/set", "update", {value["id"]: value}, using=[CORE, MASKED_EMAIL])

    # Composed account mail

    @staticmethod
    def account_message_id(account_id, action):
        return account_message_id(account_id, action.request_id, action.from_address)

    def _open(self, message):
        return self.account_raw(message), lambda part: self.download_blob(part["blobId"])

    def _unchanged_state(self, identity, state):
        """The newest account state, once the provider's own list of changes proves that this draft is not in it."""
        for _ in range(4):
            result = self.call("Email/changes", {"sinceState": state, "maxChanges": 500})
            valid = valid_changes(result, state, "created", "updated", "destroyed")
            if valid and identity in result["created"] + result["updated"] + result["destroyed"]:
                raise ProviderError("account_draft_changed", status=409)
            if not valid or result["hasMoreChanges"] and result["newState"] == state:
                raise ProviderError("account_draft_changes_invalid", status=409)
            state = result["newState"]
            if not result["hasMoreChanges"]:
                return state
        raise ProviderError("account_draft_changes_incomplete", status=409)

    def _write_beside_draft(self, method, arguments, identity, since_state):
        """A write that depends on an unchanged draft. Other mail moves the account state on, so a definite mismatch,
        which had no effect, is tried once more."""
        for last in (False, True):
            state = self._unchanged_state(identity, since_state)
            try:
                return self.call(method, {**arguments, "ifInState": state}, write=True)
            except ProviderError as exc:
                if last or exc.uncertain or exc.code != "jmap_stateMismatch":
                    raise

    def account_create_draft(self, action):
        self._sender_identity(action)
        body, attachments = self._composed(action)
        reply = self._reply_headers(self.account_raw(action.reply_message_id)) if action.reply_message_id else {}
        blob = self._upload(self.account_mime(action, body, attachments, **reply,
            message_id=self.account_message_id(self.account_id, action)))
        if not blob.get("blobId"):
            raise ProviderError("invalid_account_upload", uncertain=True)
        drafts = self._role_folder("drafts", "account_drafts_folder_missing")
        arguments = {"emails": {"prepared": {"blobId": blob["blobId"], "mailboxIds": {drafts: True}, "keywords": {"$draft": True}}}}
        if action.action == "update_draft":
            result = self._write_beside_draft("Email/import", arguments, action.message_id, action.expected_state)
        else:
            result = self.call("Email/import", arguments, write=True)
        return {"draft": self.created(result), "expected_state": result.get("newState")}

    def account_update_draft(self, action):
        """Imports a replacement and then deletes the old draft: a JMAP message cannot be edited."""
        if not self.account_raw(action.message_id).get("keywords", {}).get("$draft"):
            raise ProviderError("account_not_a_draft", status=409)
        replacement = self.account_create_draft(action)
        if not replacement["expected_state"]:
            raise ProviderError("account_draft_replacement_unconfirmed", uncertain=True)
        try:
            result = self._write_beside_draft("Email/set", {"destroy": [action.message_id]}, action.message_id,
                replacement["expected_state"])
            retained = bool(result.get("notDestroyed")) or action.message_id not in result.get("destroyed", [])
        except ProviderError:
            retained = True
        return {**replacement, "replaces": action.message_id, "old_draft_retained": retained}

    def account_find_draft(self, request_id):
        ids = self._matching_ids("Email/query", {"header": ["X-Qorqut-Request", request_id]}, "account_draft_ambiguous",
            status=409)
        if not ids:
            return None
        raw = self.account_raw(ids[0], metadata=True)
        if not raw.get("keywords", {}).get("$draft"):
            raise ProviderError("account_draft_not_draft", status=409)
        return raw

    def _draft_matches(self, draft_id, action):
        body, attachments = self._composed(action)
        raw = self.account_raw(draft_id)
        found = raw.get("attachments") or []
        return (self._text_matches(raw, action, body) and [(item.get("name"), item.get("type"), item.get("size")) for item in found]
            == [(item["name"], item["type"], len(item["content"])) for item in attachments]
            and all(digest_of(self.download_blob(item["blobId"])) == approved["sha256"] for item, approved in zip(found, attachments)))

    def account_send(self, draft_id, identity_id=None, *, action=None):
        identity = self._submission_identity(identity_id, action)
        draft = self.account_raw(draft_id, metadata=True)
        if not draft.get("keywords", {}).get("$draft"):
            raise ProviderError("account_message_is_not_draft", status=409)
        if action is not None and not self._draft_matches(draft_id, action):
            raise ProviderError("account_draft_content_changed", status=409)
        sent = self._role_folder("sent", "account_sent_folder_missing")
        sender, recipients = (identity["email"], []) if action is None else (action.from_address,
            [*action.to, *action.cc, *action.bcc])
        return self._submit(draft_id, identity["id"], sender, recipients, {"keywords/$draft": None,
            **{"mailboxIds/" + folder: None for folder in draft.get("mailboxIds", {})}, "mailboxIds/" + sent: True})

    def _submit(self, draft_id, identity_id, sender, recipients, updates):
        result = self.call("EmailSubmission/set", {"create": {"prepared": {"emailId": draft_id, "identityId": identity_id,
            "envelope": {"mailFrom": {"email": sender}, "rcptTo": [{"email": value} for value in recipients]}}},
            "onSuccessUpdateEmail": {"#prepared": updates}}, write=True)
        return {"submission": self.created(result), **({"partial": True} if result.get("notCreated") else {})}

    def account_submission(self, draft_id, *, action=None):
        """The final submission of this draft, or None; one that differs from the approval is an error."""
        ids = self._matching_ids("EmailSubmission/query", {"emailIds": [draft_id]}, "account_submission_ambiguous", status=409)
        found = self.call("EmailSubmission/get", {"ids": ids}).get("list", []) if ids else []
        if len(found) != 1 or found[0].get("emailId") != draft_id or found[0].get("undoStatus") != "final":
            return None
        if action is not None:
            if found[0].get("identityId") != action.identity_id:
                raise ProviderError("account_submission_identity_changed", status=409)
            if not self._envelope_matches(found[0], action.from_address, [*action.to, *action.cc, *action.bcc]):
                raise ProviderError("account_submission_envelope_changed", status=409)
        return found[0]

    @staticmethod
    def _envelope_matches(submission, sender, recipients):
        envelope = submission.get("envelope") or {}
        return (envelope.get("mailFrom", {}).get("email", "").lower() == sender.lower()
            and sorted(lowered(envelope.get("rcptTo"))) == sorted(value.lower() for value in recipients))

    # Arrivals

    def _email_state(self):
        state = self.get_raw([], metadata=True).get("state")
        if not isinstance(state, str) or not state:
            raise ProviderError("invalid_account_arrivals_state")
        return state

    def account_arrivals(self, cursor):
        """New inbox mail since cursor, an Email state, as {"cursor", "items"}; None asks for the position alone."""
        if cursor is None:
            return {"cursor": self._email_state(), "items": []}
        if not isinstance(cursor, str) or not cursor:
            raise ProviderError("invalid_account_arrivals_cursor", status=400)
        folders = self.account_folders()
        inbox = next((item["id"] for item in folders if item.get("role") == "inbox"), None)
        if inbox is None:
            raise ProviderError("account_inbox_folder_missing", status=503)
        sent = [item["id"] for item in folders if item.get("role") == "sent"]
        own, found = None, []
        for _ in range(self.ARRIVAL_MAX_PAGES):
            try:
                changes = self.call("Email/changes", {"sinceState": cursor, "maxChanges": self.ARRIVAL_PAGE})
            except ProviderError as exc:
                if exc.code != "jmap_cannotCalculateChanges":
                    raise
                # The server forgot this position: go on from now without what it can no longer list.
                cursor = self._email_state()
                break
            listed = [] if valid_changes(changes, cursor, "created") else None
            if listed == [] and changes["created"]:
                own = own or {own_address(self.session().get("username")),
                    *(own_address(item.get("email")) for item in self.account_identities())}
                listed = self.call("Email/get", {"ids": changes["created"], "properties": self.ARRIVAL_FIELDS}).get("list")
            if not isinstance(listed, list):
                raise ProviderError("invalid_account_arrivals_response")
            for raw in listed:
                boxes, sender = raw.get("mailboxIds") or {}, (raw.get("from") or [{}])[0]
                if (boxes.get(inbox) and not (raw.get("keywords") or {}).get("$draft") and not any(map(boxes.get, sent))
                        and (sender.get("email") or "").strip().lower() not in own):
                    found.append(raw)
            finished = not changes["hasMoreChanges"] or changes["newState"] == cursor
            cursor = changes["newState"]
            if finished:
                break
        return {"cursor": cursor, "items": [self._arrival(raw) for raw in
            sorted(found, key=lambda item: (item.get("receivedAt") or "", item["id"]))]}

    @staticmethod
    def _arrival(raw):
        sender = (raw.get("from") or [{}])[0]
        name, email = one_line(sender.get("name"), 200), one_line(sender.get("email"), 254)
        return {"message_id": raw["id"], "thread_id": raw.get("threadId"),
            "sender": f"{name} <{email}>" if name and email else email or name or "",
            "subject": one_line(raw.get("subject"), 998) or "", "received_at": raw.get("receivedAt")}

    # Project mail

    def _private_folders(self):
        return self.settings.history.private_folder_ids if self.settings.history else []

    def folders(self):
        result = self.call("Mailbox/get", {"properties": ["id", "name", "role", "myRights"]})
        found = {item["id"]: item for item in result["list"]}
        self.validate_folders(found)
        return found

    def validate_folders(self, found):
        for identities, code in (([box.folder_id for box in self.settings.mailboxes], "project_folder_missing_or_not_dedicated"),
                (self._private_folders(), "private_history_folder_missing_or_not_dedicated")):
            for folder in map(found.get, identities):
                if not folder or folder.get("role") or not folder.get("myRights", {}).get("mayReadItems"):
                    raise ProviderError(code)

    def owner(self, raw):
        """The one project mailbox a message is filed in; None for private mail and for mail in several projects."""
        filed = raw.get("mailboxIds", {})
        matches = [box for box in self.settings.mailboxes if filed.get(box.folder_id)]
        return matches[0] if len(matches) == 1 and not any(map(filed.get, self._private_folders())) else None

    def get_raw(self, ids, *, metadata=False, include_mime=False):
        if metadata:
            return self.call("Email/get", {"ids": ids, "properties": ["id", "mailboxIds"]})
        return self.call("Email/get", {"ids": ids, "properties": [*FIELDS, "blobId"] if include_mime else FIELDS,
            "fetchAllBodyValues": True, "maxBodyValueBytes": MAX_MESSAGE_BYTES})

    def _scoped_raw(self, mailbox, identity, **content):
        for options in ({"metadata": True}, content):  # The body is read only once the message is known to be ours.
            items = self.get_raw([identity], **options).get("list", [])
            if len(items) != 1 or self.owner(items[0]) != mailbox:
                raise ProviderError("message_outside_project", status=404)
        return items[0]

    def get_message(self, mailbox, identity):
        return self.normalize(self._scoped_raw(mailbox, identity))

    def get_message_mime(self, mailbox, identity):
        raw = self._scoped_raw(mailbox, identity, include_mime=True)
        if not raw.get("blobId"):
            raise ProviderError("provider_message_mime_missing")
        return self.normalize(raw), self.download_blob(raw["blobId"])

    @staticmethod
    def normalize(raw):
        return normalize_message(raw, REQUEST_HEADER)

    def delta(self, cursor=None):
        """One page of project mail after cursor; without one, or in phase "initial", of the first listing."""
        saved = json.loads(cursor) if cursor else {}
        if not saved or saved.get("phase") == "initial":
            state = saved.get("state") or self.get_raw([], metadata=True)["state"]
            result = self.call("Email/query", {"filter": {"operator": "OR", "conditions": [
                {"inMailbox": box.folder_id} for box in self.settings.mailboxes]},
                "sort": [{"property": "receivedAt", "isAscending": True}], "position": saved.get("position", 0),
                "limit": 100, "calculateTotal": True})
            if saved.get("queryState") and saved["queryState"] != result["queryState"]:
                raise ProviderError("initial_query_changed", status=410)
            ids, destroyed, following = result["ids"], [], {"state": state}
            position = result["position"] + len(ids)
            more = position < result["total"]
            if more:
                if not ids:
                    raise ProviderError("invalid_jmap_pagination")
                following.update(phase="initial", position=position, queryState=result["queryState"])
        else:
            result = self.call("Email/changes", {"sinceState": saved["state"], "maxChanges": 100})
            ids = list(dict.fromkeys(result["created"] + result["updated"]))
            destroyed, more, following = result["destroyed"], result["hasMoreChanges"], {"state": result["newState"]}
        # Bodies are read for project mail only.
        metadata = self.get_raw(ids, metadata=True)["list"] if ids else []
        allowed = [item["id"] for item in metadata if self.owner(item)]
        items = [self.normalize(item) for item in (self.get_raw(allowed)["list"] if allowed else []) if self.owner(item)]
        gone = {*destroyed, *ids} - {item["id"] for item in items}
        return {"items": items, "destroyed": list(gone | set(destroyed)), "cursor": json.dumps(following, sort_keys=True),
            "complete": not more}

    def collect_history(self, archive):
        """Archives one page of changes after the pinned start; the cursor moves only when all of them are stored."""
        config, cursor = archive.config, archive.cursor()
        account_wide = config.capture_scope == "account"
        archive.metadata_observation("provider.capture_configuration", {"capture_scope": config.capture_scope,
            "project_folder_ids": sorted(box.folder_id for box in self.settings.mailboxes),
            "private_folder_ids": sorted(config.private_folder_ids)}, provenance={"cursor": cursor})
        catalog = self.call("Mailbox/get", {"ids": None})
        folders = catalog.get("list")
        if catalog.get("notFound") or not is_catalog(folders):
            raise ProviderError("history_mailbox_catalog_invalid")
        archive.metadata_observation("provider.mailbox_catalog", {
            "catalog": {**catalog, "list": sorted(folders, key=lambda item: item["id"])}},
            provenance={"cursor": cursor, "capture_scope": config.capture_scope})
        if not account_wide:
            self.validate_folders({item["id"]: item for item in folders})
        delta = self.call("Email/changes", {"sinceState": cursor, "maxChanges": 20})
        if not valid_changes(delta, delta.get("oldState"), "created", "updated", "destroyed"):
            raise ProviderError("history_changes_invalid")
        provenance = {"capture_scope": config.capture_scope, "since_state": cursor, "new_state": delta["newState"],
            "mailbox_state": catalog.get("state")}
        for identity in dict.fromkeys(delta["created"] + delta["updated"]):
            self._archive_message(archive, identity, account_wide,
                {**provenance, "change": "created" if identity in delta["created"] else "updated"})
        for identity in delta["destroyed"]:
            if account_wide or archive.observed(identity):
                archive.observation(identity, {"id": identity, "removed": True}, provenance={**provenance, "change": "destroyed"})
        archive.advance(delta["newState"])
        return {"state": "partial" if delta["hasMoreChanges"] else "synced"}

    def _archive_message(self, archive, identity, account_wide, provenance):
        def only(response):
            values = response.get("list", [])
            if values == []:
                return None
            if not is_list(values, dict) or [item.get("id") for item in values] != [identity]:
                raise ProviderError("history_message_metadata_invalid")
            return values[0]

        def captured(raw):
            return account_wide or self.owner(raw) or any(map(raw.get("mailboxIds", {}).get, archive.config.private_folder_ids))

        def mark(**state):
            archive.observation(identity, {"id": identity, **state}, provenance=provenance)

        response = self.get_raw([identity], metadata=True)
        raw = only(response)
        if raw is None:
            if account_wide:
                if identity not in response.get("notFound", []):
                    raise ProviderError("history_message_metadata_invalid")
                mark(unavailable=True, reason="not_found_after_change")
                archive.collection_gap("history_message_unavailable", message_id=identity)
            elif archive.observed(identity):
                mark(removed=True)
            return
        if captured(raw):
            response = self.call("Email/get", {"ids": [identity], "properties": HISTORY_FIELDS,
                "bodyProperties": HISTORY_BODY_FIELDS, "fetchAllBodyValues": True, "maxBodyValueBytes": MAX_MESSAGE_BYTES})
            raw = only(response)
            if raw is None:
                raise ProviderError("history_message_disappeared")
        if not captured(raw):  # Also when it was moved between the two reads.
            if archive.observed(identity):
                mark(outside_capture_folders=True)
            return
        if not raw.get("blobId"):
            raise ProviderError("history_mime_blob_missing")
        mime = self.download_blob(raw["blobId"])
        archive.observation(identity, {**raw, "mime_base64": base64.b64encode(mime).decode(), "mime_sha256": digest_of(mime),
            "mime_size": len(mime)}, provenance={**provenance, "email_state": response.get("state")})

    # Approved project sends

    @staticmethod
    def mime(message, parent=None):
        headers = {"Date": formatdate(usegmt=True),
            "Message-ID": f"<qorqut.{message.digest()}@{message.from_address.split('@')[1]}>",
            "X-Qorqut-Request": message.request_id, "Reply-To": message.reply_to or None}
        if parent:
            identity = parent.get("internetMessageId")
            if not identity:
                raise ProviderError("reply_parent_missing_message_id")
            earlier = [f"<{value.strip('<>')}>" for value in parent.get("references", [])[-30:]]
            headers.update({"In-Reply-To": identity, "References": " ".join([*earlier, identity])})
        return build_mime(PROJECT_POLICY, message, message.body,
            [(item.filename, item.content_type, item.content()) for item in message.attachments], headers)

    def identity(self, mailbox, sender, message=None, *, identities=None):
        try:
            if message is not None:
                self.settings.sender(mailbox, message)
            elif not mailbox.accepts_sender(sender):
                raise ValueError("Sender is outside the registered mailbox")
        except ValueError as exc:
            raise ProviderError("sender_outside_project") from exc
        if identities is None:
            identities = self.call("Identity/get")["list"]
        matches = [item for item in identities if item.get("email", "").lower() == sender]
        if len(matches) != 1:
            raise ProviderError("fastmail_sender_identity_missing_or_ambiguous")
        if matches[0].get("bcc") or matches[0].get("replyTo"):  # They would add recipients nobody approved.
            raise ProviderError("fastmail_identity_remove_auto_bcc_and_reply_to")
        return matches[0]["id"]

    def composed_project_message(self, mailbox, message):
        if not message.forward_message_id:
            return message
        from .project import ProjectMailService
        ProjectMailService(self.settings, self)._scoped_metadata(mailbox, message.forward_message_id, [message.forward_message_id])
        body, attachments = self._composed(message)
        return message.model_copy(update={"body": body, "attachments": [Attachment(filename=item["name"],
            content_type=item["type"], sha256=item["sha256"], data_base64=base64.b64encode(item["content"]).decode())
            for item in attachments]})

    def _import(self, mailbox, blob, keywords, **values):
        if blob.get("accountId") != self.account_id or not blob.get("blobId"):
            raise ProviderError("invalid_fastmail_upload", uncertain=True)
        return self.created(self.call("Email/import", {"emails": {"prepared": {"blobId": blob["blobId"],
            "mailboxIds": {mailbox.folder_id: True}, "keywords": keywords, **values}}}, write=True))["id"]

    def create_draft(self, mailbox, message):
        self.identity(mailbox, message.from_address, message)
        self.folders()
        parent = self.get_message(mailbox, message.reply_message_id) if message.reply_message_id else None
        blob = self._upload(self.mime(self.composed_project_message(mailbox, message), parent))
        return self.get_message(mailbox, self._import(mailbox, blob, {"$draft": True}))

    def find_observed_mime(self, mailbox, message_id, content):
        """The project's own copy of a message collected elsewhere, or None. Ownership is settled from metadata, so that
        the body of a foreign copy is never read."""
        identity = internet_message_id(message_id)
        if identity is None:
            raise ProviderError("outlook_import_message_id_missing")
        result = self.call("Email/query", {"filter": {"header": ["Message-ID", identity]}, "limit": 10, "calculateTotal": True})
        ids, total = result.get("ids"), result.get("total")
        if not isinstance(ids, list) or type(total) is not int or total != len(ids) or total > 10:
            raise ProviderError("outlook_import_lookup_ambiguous")
        if not ids:
            return None
        values = self.call("Email/get", {"ids": ids, "properties": ["id", "blobId", "mailboxIds", "messageId"]})
        if values.get("notFound") or len(values.get("list", [])) != len(ids):
            raise ProviderError("outlook_import_lookup_incomplete")
        matches = [item for item in values["list"] if identity in map(internet_message_id, item.get("messageId", []))]
        if not matches:
            return None
        owned = [item for item in matches if self.owner(item) == mailbox]
        if len(owned) != 1:
            raise ProviderError("outlook_import_lookup_ambiguous" if owned else "outlook_import_conflicting_owner")
        if not owned[0].get("blobId"):
            raise ProviderError("outlook_import_lookup_incomplete")
        if mime_content_digest(self.download_blob(owned[0]["blobId"])) != mime_content_digest(content):
            raise ProviderError("outlook_import_content_conflict")
        return self.get_message(mailbox, owned[0]["id"])

    def import_observed_mime(self, mailbox, content, *, message_id, received_at=None, is_read=False):
        if mailbox not in self.settings.mailboxes or not isinstance(content, bytes) or len(content) > MAX_MESSAGE_BYTES:
            raise ProviderError("outlook_import_invalid_content")
        identity = internet_message_id(message_id)
        found = BytesParser(policy=default).parsebytes(content).get_all("Message-ID", [])
        if identity is None or [internet_message_id(str(value)) for value in found] != [identity]:
            raise ProviderError("outlook_import_message_id_changed")
        # Checked before the upload: a bad date must not leave a half-done write.
        values = {} if received_at is None else {"receivedAt": jmap_utc_date(received_at)}
        self.folders()
        try:
            blob = self._upload(content)
        except ProviderError as exc:
            # A blob alone creates no message, so the caller may safely try again.
            raise ProviderError(exc.code, status=exc.status, retry_after=exc.retry_after) from exc
        imported = self._import(mailbox, blob, {"$seen": True} if is_read else {}, **values)
        try:
            return self.get_message(mailbox, imported)
        except ProviderError as exc:
            raise ProviderError(exc.code, status=exc.status, uncertain=True) from exc

    def find_draft(self, mailbox, request_id):
        ids = self._matching_ids("Email/query", {"operator": "AND", "conditions": [{"inMailbox": mailbox.folder_id},
            {"header": ["X-Qorqut-Request", request_id]}]}, "ambiguous_provider_draft")
        return self.get_message(mailbox, ids[0]) if ids else None

    def attachments(self, mailbox, message_id):
        return self.get_message(mailbox, message_id)["attachments"]

    def attachment(self, mailbox, message_id, attachment_id):
        if not any(item["id"] == attachment_id for item in self.attachments(mailbox, message_id)):
            raise ProviderError("attachment_outside_project", status=404)
        return self.download_blob(attachment_id)

    def send_draft(self, mailbox, draft_id, message):
        identity = self.identity(mailbox, message.from_address, message)
        return self._submit(draft_id, identity, message.from_address, message.envelope_recipients(),
            {"keywords/$draft": None})["submission"]

    def submission(self, mailbox, draft_id, message):
        ids = self._matching_ids("EmailSubmission/query", {"emailIds": [draft_id]}, "ambiguous_provider_submission")
        if not ids:
            return None
        found = self.call("EmailSubmission/get", {"ids": ids})["list"]
        if len(found) != 1:
            raise ProviderError("invalid_provider_submission")
        if (found[0].get("emailId") != draft_id
                or not self._envelope_matches(found[0], message.from_address, message.envelope_recipients())):
            raise ProviderError("provider_submission_changed")
        return found[0]
