"""Gmail account provider for the email engine, over the Gmail REST API (``httpx``, no Google client library).

``Gmail`` serves the same provider surface ``Fastmail`` gives ``AccountMailService`` (every ``account_*`` method, ``account_id``,
``session()``) plus ``account_arrivals``, with the same return shapes, so the Qorqbot tools written against the Fastmail shapes
read Gmail unchanged. Access tokens come from ``google_token.GoogleToken`` (refresh-token grant, cached, thread-safe). The one
scope used is ``gmail.modify``: read, label, draft, send; Google offers no permanent delete under it.

MAPPING (a choice, recorded here so a correction is one place)
- Folders are Gmail labels: the system labels ``INBOX SENT DRAFT TRASH SPAM STARRED IMPORTANT`` and ``CATEGORY_*`` plus every user
  label (ids such as ``Label_12``), and ONE virtual folder ``ARCHIVE`` (role ``archive``) that holds every message with none of
  ``INBOX SENT DRAFT TRASH SPAM``. ``UNREAD`` and ``CHAT`` are labels but not folders. Folder roles follow JMAP names
  (``inbox sent drafts trash junk flagged important archive``). A nested user label keeps its full ``Parent/Child`` name.
- A message's ``mailboxIds`` are its label ids (without ``UNREAD``/``CHAT``, plus ``ARCHIVE`` when it applies). Its ``keywords``
  are ``$seen`` (no ``UNREAD`` label), ``$flagged`` (``STARRED``), ``$draft`` (``DRAFT``) and every user label id.
- ``seen`` = absence of ``UNREAD``; ``flagged`` = ``STARRED``; ``add_keywords``/``remove_keywords`` = adding/removing user labels
  by id (a system label id is refused); ``move_to_folder_id`` = add that label and remove ``INBOX`` (``INBOX``: add it;
  ``ARCHIVE``: remove ``INBOX``; ``TRASH``: ``messages.trash``; ``SENT`` and ``DRAFT``: refused); ``trash`` = ``messages.trash``;
  ``restore`` = ``messages.untrash``. ``answered`` has no Gmail equivalent and is refused with ``not_supported``.
- ``expected_state``: for a message (and a draft) its Gmail ``historyId``; for folders a SHA-256 digest of the label list
  (id and name of every folder). A mismatch raises ``jmap_stateMismatch`` (400), the name Fastmail's conflict carries.
  Gmail has no conditional write: the check and the write are two requests, a gap Fastmail's ``ifInState`` does not have.
- Nothing here deletes mail for good: ``account_delete_message`` raises ``not_supported``. Folder create, rename and delete map to
  user labels; a system label (or ``ARCHIVE``) is refused. Deleting a label leaves its messages.
- Identities are ``settings.sendAs`` entries (the address is the identity id), primary first and marked ``isPrimary``/
  ``isDefault``; an alias whose verification is not ``accepted`` is left out. ``replyTo`` is filled from the alias's reply-to
  address and ``bcc`` is always empty (Gmail has no automatic Bcc); a set ``replyTo`` blocks that identity exactly as it does
  for Fastmail.
- An attachment's id is the MIME ``partId`` (Gmail documents it as immutable; the API's ``attachmentId`` can change between
  reads) and ``root`` for a message that is one single part.
- A draft's id is Gmail's draft id; the tools may also give a draft's message id (a search returns message ids) and
  ``account_update_draft`` finds the draft that holds it. Updating a draft keeps the draft id and changes the message id.
- Composed mail is the MIME Fastmail would build (same headers, reply and forward threading, attachments, the same checks that
  the bytes carry exactly the approved sender, recipients, subject, body and attachments), with a Message-ID generated from the
  account and request id: ``<qorqut.account.<40 hex>@<domain of the account's own address>>``. The domain is the account's
  because ``account_find_draft(request_id)`` has only the request id to rebuild it from (Fastmail uses the sender's domain).
- Send is ``drafts.send`` exactly once and never retried, not even after a 401. A failure of the send request itself is
  ``ProviderError(uncertain=True)`` when it may have reached Google (a lost connection, a timeout, a 5xx, an unreadable
  answer); a complete Google 4xx answer is a definite refusal. A receipt is reconciled by looking in ``SENT`` (see
  ``account_submission``).
- Arrivals use the Gmail ``historyId`` as the cursor (see ``account_arrivals``).

ERRORS become ``ProviderError`` codes: 401 or ``invalid_grant`` -> ``reconnect_required``; 403 ``accessNotConfigured`` ->
``gmail_api_not_enabled``; 403 ``insufficientPermissions`` -> ``scope_missing``; 404 -> ``not_found``; 429 or a rate-limit reason
-> ``rate_limited``; 5xx or a network failure -> ``unavailable``; any other 400 -> ``invalid_request``, 403 -> ``forbidden``,
409 -> ``conflict``. No error text carries a token, an address, a subject or a body; a code's ``detail`` is at most Google's
short reason name.

Every assumption about Google's behaviour that could not be confirmed from Google's public documentation is marked
``# ASSUMED:`` so a correction after the first real test is one place (this file and ``google_token.py``).
"""

from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP, default
from email.utils import formataddr, getaddresses, parsedate_to_datetime
from urllib.parse import quote

import httpx

from .fastmail import ProviderError
from .google_token import GMAIL_SCOPE, GoogleToken
from .models import MAX_ATTACHMENT_BYTES, MAX_MESSAGE_BYTES

API = "https://gmail.googleapis.com/gmail/v1/users/me"
REQUEST_HEADER = "header:X-Qorqut-Request:asText"
ACCOUNT_READ_BODY_BYTES = 128 * 1024
ACCOUNT_MAX_RESULTS = 100
LIST_PAGE = 500
MAX_SKIP = 10_000
MAX_PAGES = 40
MAX_BODY_FETCH = 1024 * 1024
ARRIVAL_BATCH = 100
ARRIVAL_SENDER_LIMIT = 200
ARRIVAL_SUBJECT_LIMIT = 300
DRAFT_SCAN_PAGES = 5
# Wire form for composed mail: the same policy Fastmail uses (CRLF, 7-bit, 998-octet lines).
ACCOUNT_MIME_POLICY = SMTP.clone(max_line_length=998, cte_type="7bit")

ARCHIVE = "ARCHIVE"
# (label id, shown name, JMAP-style role), in the order a person expects to see them.
CORE_FOLDERS = (("INBOX", "Inbox", "inbox"), ("ARCHIVE", "Archive", "archive"), ("SENT", "Sent", "sent"),
    ("DRAFT", "Drafts", "drafts"), ("SPAM", "Spam", "junk"), ("TRASH", "Trash", "trash"),
    ("STARRED", "Starred", "flagged"), ("IMPORTANT", "Important", "important"))
FOLDER_NAMES = {key: (name, role) for key, name, role in CORE_FOLDERS}
CATEGORY_NAMES = {"CATEGORY_PERSONAL": "Personal", "CATEGORY_SOCIAL": "Social", "CATEGORY_PROMOTIONS": "Promotions",
    "CATEGORY_UPDATES": "Updates", "CATEGORY_FORUMS": "Forums"}
NOT_FOLDERS = frozenset({"UNREAD", "CHAT"})
PLACES = frozenset({"INBOX", "SENT", "DRAFT", "TRASH", "SPAM"})
NO_ADD = frozenset({"SENT", "DRAFT", ARCHIVE})
USER_LABEL = re.compile(r"^Label_[0-9]+$")  # ASSUMED: Gmail user label ids look like ``Label_12``; system ids are fixed names.
ID = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
PART = re.compile(r"^(root|[0-9]+(\.[0-9]+)*)$")
REASON = re.compile(r"^[A-Za-z_]{1,60}$")
ARCHIVE_QUERY = "-in:inbox -in:sent -in:drafts -in:trash -in:spam -in:chats"  # ASSUMED: these are Gmail search operators.
RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "RATE_LIMIT_EXCEEDED",
    "RESOURCE_EXHAUSTED", "quotaExceeded"})


def internet_message_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    return "<" + value + ">" if re.fullmatch(r"[^<>\s@]+@[^<>\s@]+", value) else None


def _msgid_query(message_id):
    # ASSUMED: ``rfc822msgid:`` takes the Message-ID without angle brackets (Google's help shows it that way; its API reference
    # shows it with them). One place to change if the real test says otherwise.
    return "rfc822msgid:" + message_id.strip("<>")


def _bare_ids(value):
    """Message ids of a ``References``/``In-Reply-To`` header, without angle brackets (as JMAP lists them)."""
    if not isinstance(value, str):
        return []
    found = re.findall(r"<([^<>\s]+)>", value)
    return found or [item for item in value.split() if "@" in item]


def _clean(value):
    return " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())


def _iso_millis(value):
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_date(value):
    try:
        moment = parsedate_to_datetime(value)
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


def _text_header(value):
    """A header value with RFC 2047 encoded words decoded; an unreadable value stays as it was."""
    value = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    try:
        return str(default.header_factory("subject", value))
    except Exception:  # noqa: BLE001 - a malformed header is shown as it arrived
        return value


def _addresses(value):
    """``[{"name", "email"}]`` of an address header, names decoded."""
    value = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    if not value:
        return []
    try:
        return [{"name": item.display_name, "email": item.addr_spec} for group in default.header_factory("to", value).groups
            for item in group.addresses if item.addr_spec]
    except Exception:  # noqa: BLE001 - fall back to the plain parser
        return [{"name": name, "email": addr} for name, addr in getaddresses([value]) if addr]


def _b64(data):
    if not isinstance(data, str):
        raise ProviderError("invalid_gmail_response", status=502)
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        raise ProviderError("invalid_gmail_response", status=502) from None


def _canonical(value):
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def _check(value, pattern, code):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ProviderError(code, status=400)
    return value


class Gmail:
    def __init__(self, account_id, address, client_id, client_secret, refresh_token, *, transport=None, timeout=30):
        if (not isinstance(account_id, str) or not ID.fullmatch(account_id) or not isinstance(address, str)
                or address.count("@") != 1 or not all(address.split("@"))):
            raise ProviderError("invalid_gmail_account", status=400)
        self.account_id = account_id
        self.address = address.strip().lower()
        self.client = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False, trust_env=False)
        try:
            self._token = GoogleToken(client_id, client_secret, refresh_token, client=self.client)
        except ProviderError:
            self.client.close()
            raise
        self.clock = lambda: datetime.now(timezone.utc)
        self._session = None
        self._session_lock = threading.Lock()

    def __repr__(self):
        return f"Gmail(account_id={self.account_id!r})"

    def close(self):
        self.client.close()

    # -- transport -------------------------------------------------------------------------------------------------
    def _call(self, method, path, *, params=None, body=None, write=False, retry=True):
        """One Gmail API request, returning the parsed JSON object (``{}`` for an empty answer).

        A 401 refreshes the access token and repeats the request once (it was refused before it ran) unless ``retry`` is False,
        which the send uses: a send is never repeated. ``write`` marks a request whose effect may already exist when the
        answer is lost, so a lost or unreadable answer is ``uncertain``.
        """
        for attempt in range(2):
            token = self._token.token()
            try:
                with self.client.stream(method, API + path, params=params, json=body,
                        headers={"Authorization": "Bearer " + token}) as response:
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_MESSAGE_BYTES * 2:
                            raise ProviderError("gmail_response_too_large", status=502, uncertain=write)
                    status, retry_after = response.status_code, response.headers.get("Retry-After", "")
            except httpx.HTTPError:
                raise ProviderError("unavailable", status=503, uncertain=write) from None
            if status == 401 and retry and attempt == 0:
                self._token.invalidate(token)
                continue
            break
        if 200 <= status < 300:
            if not data:
                return {}
            try:
                result = json.loads(data)
            except ValueError:
                result = None
            if not isinstance(result, dict):
                raise ProviderError("invalid_gmail_response", status=502, uncertain=write)
            return result
        raise self._failure(status, bytes(data), retry_after, write)

    @staticmethod
    def _failure(status, data, retry_after, write):
        error = {}
        if len(data) <= 16 * 1024:
            try:
                parsed = json.loads(data)
                error = parsed.get("error") if isinstance(parsed, dict) else {}
            except ValueError:
                error = {}
        error = error if isinstance(error, dict) else {}
        reasons = [item.get("reason") for key in ("errors", "details") for item in (error.get(key) or [])
            if isinstance(item, dict)]
        reasons.append(error.get("status"))
        reasons = [value for value in reasons if isinstance(value, str) and REASON.fullmatch(value)]
        found = set(reasons)
        detail = {"type": reasons[0]} if reasons else None
        wait = min(int(retry_after), 3600) if retry_after.isdigit() else None
        # Only a complete 4xx answer proves the request was refused; anything else may have taken effect.
        uncertain = write and not 400 <= status < 500
        # ASSUMED: Google's JSON error body lists ``reason`` names under ``error.errors`` (and ``error.details`` for the
        # ErrorInfo form): ``accessNotConfigured`` / ``SERVICE_DISABLED`` when the Gmail API is off in the app's project,
        # ``insufficientPermissions`` / ``ACCESS_TOKEN_SCOPE_INSUFFICIENT`` for a missing scope, ``authError`` for a bad token.
        if status == 401 or found & {"authError", "invalid_grant"}:
            return ProviderError("reconnect_required", status=401, detail=detail)
        if found & {"accessNotConfigured", "SERVICE_DISABLED"}:
            return ProviderError("gmail_api_not_enabled", status=403, detail=detail)
        if found & {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}:
            return ProviderError("scope_missing", status=403, detail=detail)
        if status == 429 or found & RATE_REASONS:
            return ProviderError("rate_limited", status=429, retry_after=wait, detail=detail)
        if status == 404:
            return ProviderError("not_found", status=404, detail=detail)
        if status >= 500:
            return ProviderError("unavailable", status=503, uncertain=uncertain, retry_after=wait, detail=detail)
        code = {400: "invalid_request", 403: "forbidden", 409: "conflict"}.get(status, "request_rejected")
        return ProviderError(code, status=status if 400 <= status < 500 else 502, uncertain=uncertain, detail=detail)

    # -- session and account ---------------------------------------------------------------------------------------
    def _profile(self):
        profile = self._call("GET", "/profile")
        if not isinstance(profile.get("emailAddress"), str) or not isinstance(profile.get("historyId"), (str, int)):
            raise ProviderError("invalid_gmail_response", status=502)
        return {**profile, "historyId": str(profile["historyId"])}

    def session(self):
        """The account's view, proven once against Gmail's own profile (also proves the key still works)."""
        with self._session_lock:
            if self._session is None:
                profile = self._profile()
                if profile["emailAddress"].lower() != self.address:
                    raise ProviderError("account_address_mismatch", status=409)
                capability = {GMAIL_SCOPE: {}}
                self._session = {"accountId": self.account_id, "capabilities": capability,
                    "accounts": {self.account_id: {"accountCapabilities": capability}}}
            return self._session

    def vacation_available(self):
        return False

    def masked_email_available(self):
        return False

    def account_set_vacation(self, value):
        raise ProviderError("account_vacation_unavailable", status=501)

    def account_set_masked_email(self, value):
        raise ProviderError("account_masked_email_unavailable", status=501)

    # -- folders (labels) ------------------------------------------------------------------------------------------
    @staticmethod
    def _folder_view(label, order):
        label_id, user = label["id"], label.get("type") == "user"
        if label_id in FOLDER_NAMES:
            name, role = FOLDER_NAMES[label_id]
        elif label_id in CATEGORY_NAMES:
            name, role = CATEGORY_NAMES[label_id], None
        else:
            name, role = str(label.get("name") or label_id), None
        return {"id": label_id, "name": name, "parentId": None, "role": role, "sortOrder": order, "isSubscribed": True,
            "type": "user" if user else "virtual" if label_id == ARCHIVE else "system",
            "myRights": {"mayReadItems": True, "mayAddItems": label_id not in NO_ADD, "mayRemoveItems": label_id not in NO_ADD,
                "mayRename": user, "mayDelete": user}}

    @staticmethod
    def _folder_state(folders):
        listing = sorted((item["id"], item["name"]) for item in folders)
        return hashlib.sha256(json.dumps(listing, separators=(",", ":")).encode()).hexdigest()

    def account_folder_catalog(self):
        """Folders plus a digest of the label list, the ``state`` an optimistic folder change is checked against."""
        labels = self._call("GET", "/labels").get("labels")
        if not isinstance(labels, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                for item in labels):
            raise ProviderError("invalid_account_folder_catalog", status=502)
        by_id = {item["id"]: item for item in labels}
        order = [key for key, _, _ in CORE_FOLDERS if key == ARCHIVE or key in by_id]
        order += sorted(key for key in by_id if key in CATEGORY_NAMES)
        order += sorted((key for key, item in by_id.items() if item.get("type") == "user"),
            key=lambda key: (str(by_id[key].get("name") or key).lower(), key))
        folders = [self._folder_view(by_id.get(key, {"id": key}) if key != ARCHIVE else {"id": ARCHIVE}, index)
            for index, key in enumerate(order)]
        return {"state": self._folder_state(folders), "folders": folders}

    def account_folders(self):
        return self.account_folder_catalog()["folders"]

    def _account_folder(self, folder_id):
        found = next((item for item in self.account_folders() if item["id"] == folder_id), None)
        if found is None:
            raise ProviderError("account_folder_not_found", status=404)
        return found

    @staticmethod
    def _expect(current, expected):
        if expected is not None and str(current) != str(expected):
            raise ProviderError("jmap_stateMismatch", status=400)

    def account_create_folder(self, name, *, parent_id=None):
        label_name = name
        if parent_id:
            parent = self._account_folder(parent_id)
            if parent["type"] != "user":
                raise ProviderError("account_protected_folder", status=409)
            label_name = parent["name"] + "/" + name
        label = self._call("POST", "/labels", body={"name": label_name, "labelListVisibility": "labelShow",
            "messageListVisibility": "show"}, write=True)
        if not isinstance(label.get("id"), str):
            raise ProviderError("missing_gmail_created_id", uncertain=True)
        folder = self._folder_view({**label, "type": "user"}, 0)
        return {"folder": folder, "provider": {"id": label["id"]}}

    def _user_folder(self, folder_id, expected_state, protected):
        catalog = self.account_folder_catalog()
        folder = next((item for item in catalog["folders"] if item["id"] == folder_id), None)
        if folder is None:
            raise ProviderError("account_folder_not_found", status=404)
        if folder_id in protected or folder["type"] != "user":
            raise ProviderError("account_protected_folder", status=409)
        self._expect(catalog["state"], expected_state)
        return folder

    def account_rename_folder(self, folder_id, name, *, expected_state=None, protected=()):
        _check(folder_id, ID, "invalid_account_folder_id")
        self._user_folder(folder_id, expected_state, protected)
        self._call("PATCH", f"/labels/{folder_id}", body={"name": name}, write=True)
        return {"folder_id": folder_id, "name": name, "provider": {"id": folder_id}}

    def account_delete_folder(self, folder_id, *, expected_state=None, protected=()):
        _check(folder_id, ID, "invalid_account_folder_id")
        self._user_folder(folder_id, expected_state, protected)
        self._call("DELETE", f"/labels/{folder_id}", write=True)
        return {"folder_id": folder_id, "provider": {"id": folder_id}}

    # -- identities ------------------------------------------------------------------------------------------------
    def account_identities(self):
        entries = self._call("GET", "/settings/sendAs").get("sendAs")
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise ProviderError("invalid_account_identity_catalog", status=502)
        found = []
        for item in entries:
            email = item.get("sendAsEmail")
            if not isinstance(email, str) or not email:
                raise ProviderError("invalid_account_identity_catalog", status=502)
            # ASSUMED: only a non-primary alias carries ``verificationStatus``; ``accepted`` means it may send.
            if item.get("verificationStatus") not in (None, "accepted"):
                continue
            reply_to = item.get("replyToAddress")
            found.append({"id": email, "name": item.get("displayName") or "", "email": email,
                "replyTo": [{"name": "", "email": reply_to}] if isinstance(reply_to, str) and reply_to else None,
                "bcc": None, "isPrimary": bool(item.get("isPrimary")), "isDefault": bool(item.get("isDefault"))})
        found.sort(key=lambda item: not item["isPrimary"])
        if found and not any(item["isDefault"] for item in found):
            found[0]["isDefault"] = True
        return found

    # -- reading ---------------------------------------------------------------------------------------------------
    def _get_message(self, identity, fmt="full", headers=()):
        _check(identity, ID, "invalid_account_message_id")
        params = [("format", fmt), *(("metadataHeaders", name) for name in headers)]
        message = self._call("GET", f"/messages/{identity}", params=params)
        if message.get("id") != identity or not isinstance(message.get("threadId"), str):
            raise ProviderError("account_message_not_found", status=404)
        return message

    @staticmethod
    def _headers(part):
        found = {}
        for item in part.get("headers") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
                # RFC 5322 unfolding: a folded value carries a line break and indentation inside it.
                found.setdefault(item["name"].lower(), re.sub(r"\r?\n[ \t]+", " ", item["value"]).strip())
        return found

    @staticmethod
    def _leaves(part, found):
        children = part.get("parts") or []
        if children and (part.get("mimeType") or "").lower() != "message/rfc822":
            for child in children:
                Gmail._leaves(child, found)
        else:
            found.append(part)
        return found

    @staticmethod
    def _part_key(part):
        return part.get("partId") or "root"

    @staticmethod
    def _is_body(part, headers):
        disposition = headers.get("content-disposition", "").split(";", 1)[0].strip().lower()
        return (not part.get("filename") and disposition != "attachment"
                and (part.get("mimeType") or "").lower() in {"text/plain", "text/html"})

    @staticmethod
    def _decode_text(data, headers):
        match = re.search(r"charset\s*=\s*\"?([A-Za-z0-9_.:-]+)", headers.get("content-type", ""), re.IGNORECASE)
        charset = "utf-8"
        if match:
            try:
                charset = codecs.lookup(match.group(1)).name
            except LookupError:
                charset = "utf-8"
        try:
            return data.decode(charset), False
        except (UnicodeDecodeError, LookupError):
            return data.decode("utf-8", errors="replace"), True

    def _part_bytes(self, message_id, part):
        body = part.get("body") or {}
        if body.get("data") is not None:
            return _b64(body["data"])
        if isinstance(body.get("attachmentId"), str) and body["attachmentId"]:
            # ASSUMED: a part too large for the message answer has no ``data`` and is read through ``attachments.get``.
            data = self._call("GET", f"/messages/{message_id}/attachments/{quote(body['attachmentId'], safe='')}").get("data")
            return _b64(data)
        return b""

    def _jmap_like(self, message, *, bodies=True):
        """The message in the JMAP ``Email`` shape ``normalize`` reads (and Fastmail's ``account_raw`` returns)."""
        payload = message.get("payload") or {}
        headers = self._headers(payload)
        labels = [item for item in message.get("labelIds") or [] if isinstance(item, str)]
        labelset = set(labels)
        mailbox = {item: True for item in labels if item not in NOT_FOLDERS}
        if not labelset & PLACES:
            mailbox[ARCHIVE] = True
        keywords = {}
        if "UNREAD" not in labelset:
            keywords["$seen"] = True
        if "STARRED" in labelset:
            keywords["$flagged"] = True
        if "DRAFT" in labelset:
            keywords["$draft"] = True
        keywords.update({item: True for item in labels if USER_LABEL.fullmatch(item)})
        texts, htmls, values, attachments = [], [], {}, []
        for part in self._leaves(payload, []):
            mime = (part.get("mimeType") or "").lower()
            if mime.startswith("multipart/"):
                continue  # a container (the root of a message read without its parts)
            name = part.get("filename") or ""
            part_headers = self._headers(part)
            disposition = part_headers.get("content-disposition", "").split(";", 1)[0].strip().lower()
            key = self._part_key(part)
            if self._is_body(part, part_headers):
                (texts if mime == "text/plain" else htmls).append({"partId": key, "type": mime})
                if not bodies:
                    continue
                size = (part.get("body") or {}).get("size") or 0
                if (part.get("body") or {}).get("data") is None and size > MAX_BODY_FETCH:
                    values[key] = {"value": "", "isTruncated": True, "isEncodingProblem": False}
                    continue
                text, problem = self._decode_text(self._part_bytes(message["id"], part), part_headers)
                encoded = text.encode()
                truncated = len(encoded) > ACCOUNT_READ_BODY_BYTES
                if truncated:
                    text = encoded[:ACCOUNT_READ_BODY_BYTES].decode("utf-8", errors="ignore")
                values[key] = {"value": text, "isTruncated": truncated, "isEncodingProblem": problem}
            else:
                attachments.append({"partId": key, "blobId": key, "name": name or "attachment",
                    "type": mime or "application/octet-stream", "size": (part.get("body") or {}).get("size") or 0,
                    "disposition": "inline" if disposition == "inline" else "attachment" if disposition else None})
        identity = _bare_ids(headers.get("message-id", ""))
        return {"id": message["id"], "threadId": message["threadId"], "historyId": str(message.get("historyId") or ""),
            "mailboxIds": mailbox, "keywords": keywords, "messageId": identity[:1],
            "inReplyTo": _bare_ids(headers.get("in-reply-to", "")), "references": _bare_ids(headers.get("references", "")),
            "from": _addresses(headers.get("from")), "to": _addresses(headers.get("to")), "cc": _addresses(headers.get("cc")),
            "bcc": _addresses(headers.get("bcc")), "replyTo": _addresses(headers.get("reply-to")),
            "subject": _text_header(headers.get("subject", "")), "sentAt": _iso_date(headers.get("date")),
            "receivedAt": _iso_millis(message.get("internalDate")), "hasAttachment": bool(attachments),
            "textBody": texts, "htmlBody": htmls, "bodyValues": values, "attachments": attachments,
            REQUEST_HEADER: headers.get("x-qorqut-request")}

    @staticmethod
    def normalize(raw):
        """The Graph-like message the Qorqbot tools read; identical in shape to ``Fastmail.normalize``."""
        address = lambda item: {"emailAddress": {"address": item.get("email", ""), "name": item.get("name") or ""}}
        text = raw.get("textBody") or raw.get("htmlBody") or []
        values = raw.get("bodyValues", {})
        body = "\n".join(values.get(part["partId"], {}).get("value", "") for part in text)
        attachments = [{"id": part["blobId"], "name": part.get("name") or "attachment",
            "contentType": part.get("type") or "application/octet-stream", "size": part.get("size", 0),
            "isInline": part.get("disposition") == "inline"} for part in raw.get("attachments") or []]
        message_ids = raw.get("messageId") or []
        return {"id": raw["id"], "conversationId": raw["threadId"], "mailboxIds": raw["mailboxIds"],
            "subject": raw.get("subject") or "", "from": address((raw.get("from") or [{}])[0]),
            **{key: [address(item) for item in raw.get(source) or []] for key, source in
                (("toRecipients", "to"), ("ccRecipients", "cc"), ("bccRecipients", "bcc"), ("replyTo", "replyTo"))},
            "body": {"contentType": "Text" if raw.get("textBody") else "HTML", "content": body},
            "bodyTruncated": any(not values.get(part["partId"])
                or values[part["partId"]].get("isTruncated")
                or values[part["partId"]].get("isEncodingProblem") for part in text),
            "keywords": raw.get("keywords", {}), "requestId": raw.get(REQUEST_HEADER),
            "isDraft": bool(raw.get("keywords", {}).get("$draft")),
            "isRead": bool(raw.get("keywords", {}).get("$seen")), "hasAttachments": bool(attachments),
            "attachments": attachments, "internetMessageId": "<" + message_ids[0].strip("<>") + ">" if message_ids else None,
            "references": raw.get("references") or [], "inReplyTo": raw.get("inReplyTo") or [],
            "receivedDateTime": raw.get("receivedAt"), "sentDateTime": raw.get("sentAt"), "webLink": None}

    def account_message(self, identity, *, body=True):
        raw = self._jmap_like(self._get_message(identity, "full"), bodies=body)
        return {"message": self.normalize(raw), "expected_state": raw["historyId"] or None}

    def account_raw(self, identity, *, metadata=False):
        return self._jmap_like(self._get_message(identity, "full"), bodies=not metadata)

    def _minimal(self, identity):
        return self._get_message(identity, "minimal")

    def _attachment_bytes(self, message, key):
        part = next((item for item in self._leaves(message.get("payload") or {}, []) if self._part_key(item) == key), None)
        if (part is None or (part.get("mimeType") or "").lower().startswith("multipart/")
                or self._is_body(part, self._headers(part))):
            raise ProviderError("account_attachment_not_found", status=404)
        content = self._part_bytes(message["id"], part)
        if len(content) > MAX_MESSAGE_BYTES:
            raise ProviderError("gmail_response_too_large", status=502)
        return content

    def account_attachment(self, identity, attachment_id):
        _check(attachment_id, PART, "invalid_account_attachment_id")
        return self._attachment_bytes(self._get_message(identity, "full"), attachment_id)

    def account_thread(self, identity, *, limit=50, position=0):
        if (not isinstance(identity, str) or not ID.fullmatch(identity) or not 1 <= limit <= ACCOUNT_MAX_RESULTS
                or position < 0):
            raise ProviderError("invalid_account_thread_page", status=400)
        thread = self._call("GET", f"/threads/{identity}", params={"format": "minimal"})
        messages = thread.get("messages")
        if thread.get("id") != identity or not isinstance(messages, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in messages):
            raise ProviderError("account_thread_not_found", status=404)
        email_ids = [item["id"] for item in messages]
        return {"id": identity, "emailIds": email_ids[position:position + limit], "position": position,
            "total": len(email_ids), "has_more": position + limit < len(email_ids)}

    # -- search ----------------------------------------------------------------------------------------------------
    @staticmethod
    def _quoted(value):
        return '"' + " ".join(str(value).replace('"', " ").split()) + '"'

    @staticmethod
    def _epoch(value):
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise ProviderError("invalid_account_search_date", status=400) from None
        return int((moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp())

    def _search_terms(self, params):
        terms, labels, spam_trash = [], [], False
        for key, value in params.items():
            value = str(value)
            if key == "q":
                terms.append(value)
            elif key in {"from", "to"}:
                terms.append(f"{key}:" + (value if re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_{}|~@-]+", value)
                    else self._quoted(value)))
            elif key == "subject":
                terms.append("subject:" + self._quoted(value))
            elif key == "in_mailbox":
                if value == ARCHIVE:
                    terms.append(ARCHIVE_QUERY)
                else:
                    labels.append(_check(value, ID, "invalid_account_search_folder"))
                    spam_trash = spam_trash or value in {"TRASH", "SPAM"}
            elif key == "has_keyword":
                if value == "$seen":
                    terms.append("-is:unread")
                elif value == "$flagged":
                    labels.append("STARRED")
                elif value == "$draft":
                    labels.append("DRAFT")
                elif value.startswith("$"):
                    raise ProviderError("not_supported", status=501)
                else:
                    labels.append(_check(value, ID, "invalid_account_search_keyword"))
            elif key in {"before", "after"}:
                terms.append(f"{key}:{self._epoch(value)}")
        return " ".join(terms), labels, spam_trash

    def account_search(self, params, *, limit=50, position=0):
        if not 1 <= limit <= ACCOUNT_MAX_RESULTS or not 0 <= position <= MAX_SKIP:
            raise ProviderError("invalid_account_search_page", status=400)
        query, labels, spam_trash = self._search_terms(params)
        ids, skipped, token, estimate, more = [], 0, None, 0, False
        for _ in range(MAX_PAGES):
            size = min(LIST_PAGE, position - skipped + limit - len(ids))
            page = [("maxResults", str(size)), *(("labelIds", label) for label in labels)]
            if query:
                page.append(("q", query))
            if spam_trash:
                page.append(("includeSpamTrash", "true"))
            if token:
                page.append(("pageToken", token))
            data = self._call("GET", "/messages", params=page)
            listed = data.get("messages") or []
            if not isinstance(listed, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    for item in listed):
                raise ProviderError("invalid_account_search_response", status=502)
            found = [item["id"] for item in listed]
            drop = min(len(found), position - skipped)
            skipped += drop
            found = found[drop:]
            room = limit - len(ids)
            ids.extend(found[:room])
            estimate = data.get("resultSizeEstimate") if isinstance(data.get("resultSizeEstimate"), int) else estimate
            token = data.get("nextPageToken") if isinstance(data.get("nextPageToken"), str) else None
            more = bool(token) or len(found) > room
            if len(ids) >= limit or not token:
                break
        else:
            more = True
        # Gmail pages by token, not offset, and only estimates a total; the total is exact once the list ended.
        total = skipped + len(ids)
        result = {"ids": ids, "position": position, "total": total, "query_state": None}
        if more:
            result["total"], result["total_estimated"] = max(estimate, total + 1), True
        return result

    # -- changing messages -----------------------------------------------------------------------------------------
    def account_update_message(self, identity, action, *, expected_state=None):
        if action.answered is not None:
            raise ProviderError("not_supported", status=501)
        message = self._minimal(identity)
        self._expect(message.get("historyId"), expected_state)
        labels = set(message.get("labelIds") or [])
        add, remove = [], []
        for value, label, wanted in ((action.seen, "UNREAD", False), (action.flagged, "STARRED", True)):
            if value is not None:
                (add if bool(value) == wanted else remove).append(label)
        destination, trash = action.move_to_folder_id, action.trash is True
        if action.add_keywords or action.remove_keywords or destination:
            folders = {item["id"]: item for item in self.account_folders()}
            for keyword in (*action.add_keywords, *action.remove_keywords):
                if keyword not in folders or folders[keyword]["type"] != "user":
                    raise ProviderError("account_label_not_found", status=404)
            add.extend(action.add_keywords)
            remove.extend(action.remove_keywords)
            if destination == "TRASH":
                trash = True
            elif destination:
                folder = folders.get(destination)
                if folder is None:
                    raise ProviderError("account_folder_not_found", status=404)
                if not folder["myRights"]["mayAddItems"] and destination != ARCHIVE:
                    raise ProviderError("account_folder_write_denied", status=403)
                if destination != ARCHIVE:
                    add.append(destination)
                if destination != "INBOX":
                    remove.append("INBOX")
        add = [item for item in dict.fromkeys(add) if item not in labels]
        remove = [item for item in dict.fromkeys(remove) if item in labels and item not in add]
        result = message
        if action.restore is True and "TRASH" in labels:
            result = self._call("POST", f"/messages/{identity}/untrash", write=True)
        if add or remove:
            result = self._call("POST", f"/messages/{identity}/modify", body={"addLabelIds": add, "removeLabelIds": remove},
                write=True)
        if trash and "TRASH" not in labels:
            result = self._call("POST", f"/messages/{identity}/trash", write=True)
        return {"message_id": identity, "provider": {"id": identity, "threadId": result.get("threadId"),
            "labelIds": result.get("labelIds") or []}}

    def account_delete_message(self, identity, *, expected_state=None):
        # No tool deletes mail for good: ``gmail.modify`` could trash, never permanently delete, and the product never asks for more.
        raise ProviderError("not_supported", status=501)

    # -- composing -------------------------------------------------------------------------------------------------
    def message_id_for(self, request_id):
        """The RFC 5322 msg-id of one account request: stable per account request, so a replay names the same Message-ID."""
        digest = hashlib.sha256(f"{self.account_id}\0{request_id}".encode()).hexdigest()[:40]
        identity = internet_message_id(f"qorqut.account.{digest}@{self.address.rsplit('@', 1)[1]}")
        if identity is None:
            raise ProviderError("account_message_id_invalid", status=400)
        return identity

    def _account_identity(self, action):
        identities = self.account_identities()
        if action.identity_id:
            identity = next((item for item in identities if item.get("id") == action.identity_id), None)
        else:
            matches = [item for item in identities if item.get("email", "").lower() == action.from_address.lower()]
            identity = matches[0] if len(matches) == 1 else None
        if (identity is None or identity.get("email", "").lower() != action.from_address.lower()
                or identity.get("bcc") or identity.get("replyTo")):
            raise ProviderError("account_sender_identity_denied", status=403)
        return identity

    def _account_composed_content(self, action):
        """The immutable body and attachments of an approved account message (a forward carries the original's)."""
        body, attachments = action.body, []
        if action.forward_message_id:
            parent_message = self._get_message(action.forward_message_id, "full")
            parent = self._jmap_like(parent_message)
            values = parent.get("bodyValues") or {}
            parts = parent.get("textBody") or parent.get("htmlBody") or []
            if any(not isinstance(values.get(part["partId"]), dict) or values[part["partId"]].get("isTruncated")
                    or values[part["partId"]].get("isEncodingProblem") for part in parts):
                raise ProviderError("account_source_body_truncated", status=409)
            normalized = self.normalize(parent)
            sender = normalized.get("from", {}).get("emailAddress", {}).get("address", "")
            subject = normalized.get("subject", "")
            quoted = normalized.get("body", {}).get("content", "")
            body = (action.body + "\n\n---------- Forwarded message ----------\n"
                f"From: {sender}\nSubject: {subject}\n\n{quoted}")
            for source in parent.get("attachments") or []:
                content = self._attachment_bytes(parent_message, source["partId"])
                if source.get("size") is not None and source.get("size") != len(content):
                    raise ProviderError("account_source_attachment_changed", status=409)
                attachments.append({"name": source.get("name") or "attachment",
                    "type": source.get("type") or "application/octet-stream", "content": content,
                    "sha256": hashlib.sha256(content).hexdigest()})
        for attachment in action.attachments:
            content = attachment.content()
            attachments.append({"name": attachment.filename, "type": attachment.content_type, "content": content,
                "sha256": attachment.sha256})
        if sum(len(item["content"]) for item in attachments) > MAX_ATTACHMENT_BYTES:
            raise ProviderError("account_attachments_too_large", status=413)
        return body, attachments

    def account_mime(self, action, body, attachments, *, message_id, in_reply_to=None, references=()):
        """Serialize the approved message as RFC 5322 bytes and prove they carry exactly what was approved (the same checks
        as ``Fastmail.account_mime``) before anything is sent to Google."""
        mail = EmailMessage(policy=ACCOUNT_MIME_POLICY)
        sent_at = self.clock()
        mail["From"] = formataddr((action.from_name, action.from_address))
        mail["To"] = ", ".join(action.to)
        if action.cc:
            mail["Cc"] = ", ".join(action.cc)
        if action.bcc:
            mail["Bcc"] = ", ".join(action.bcc)
        mail["Subject"], mail["Date"] = action.subject, sent_at
        mail["Message-ID"] = message_id
        mail["X-Qorqut-Request"] = action.request_id
        if in_reply_to:
            mail["In-Reply-To"] = in_reply_to
            mail["References"] = " ".join([*references, in_reply_to])
        mail.set_content(body)
        for attachment in attachments:
            main, sub = attachment["type"].split("/", 1)
            mail.add_attachment(attachment["content"], maintype=main, subtype=sub, filename=attachment["name"])
        content = mail.as_bytes()
        if len(content) > MAX_MESSAGE_BYTES:
            raise ProviderError("account_message_too_large", status=413)
        self._verify_account_mime(content, action, body, attachments, message_id=message_id, sent_at=sent_at)
        return content

    @staticmethod
    def _verify_account_mime(content, action, body, attachments, *, message_id, sent_at):
        def invalid(reason):
            raise ProviderError("account_mime_invalid", status=400, detail={"description": reason})
        if re.search(rb"(?<!\r)\n|\r(?!\n)", content):
            invalid("bare CR or LF line ending")
        if any(octet > 127 for octet in content) or b"\0" in content:
            invalid("non-ASCII or NUL octet")
        if max(map(len, content.split(b"\r\n"))) > 998:
            invalid("line longer than 998 octets")
        parsed = BytesParser(policy=SMTP).parsebytes(content)
        senders = parsed["From"].addresses if parsed["From"] is not None else ()
        if (len(senders) != 1 or senders[0].addr_spec.lower() != action.from_address.lower()
                or senders[0].display_name != action.from_name):
            invalid("sender differs from the approved sender")
        for key, approved in (("To", action.to), ("Cc", action.cc), ("Bcc", action.bcc)):
            found = [item.addr_spec.lower() for item in parsed[key].addresses] if parsed[key] is not None else []
            if found != [value.lower() for value in approved]:
                invalid(key.lower() + " recipients differ from the approved recipients")
        if str(parsed["Subject"]) != action.subject:
            invalid("subject differs from the approved subject")
        if str(parsed["Message-ID"]) != message_id or str(parsed["X-Qorqut-Request"]) != action.request_id:
            invalid("request correlation headers differ")
        date = parsed["Date"].datetime if parsed["Date"] is not None else None
        if date is None or date.utcoffset() is None or date != sent_at.replace(microsecond=0):
            invalid("Date is missing, naive or inconsistent")
        text = parsed.get_body(preferencelist=("plain",))
        if text is None or _canonical(text.get_content()) != _canonical(body):
            invalid("body differs from the approved body")
        found = list(parsed.iter_attachments())
        if len(found) != len(attachments) or any(
                part.get_filename() != expected["name"] or part.get_content_type() != expected["type"].lower()
                or hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest() != expected["sha256"]
                for part, expected in zip(found, attachments)):
            invalid("attachments differ from the approved attachments")

    def _compose(self, action):
        """The MIME bytes (base64url) and the thread a reply joins, for a create or an update of a draft."""
        self._account_identity(action)
        body, attachments = self._account_composed_content(action)
        in_reply_to, references, thread_id = None, [], None
        if action.reply_message_id:
            parent = self._get_message(action.reply_message_id, "metadata",
                ("Message-ID", "References", "In-Reply-To"))
            headers = self._headers(parent.get("payload") or {})
            ids = _bare_ids(headers.get("message-id", ""))
            if not ids:
                raise ProviderError("account_source_missing_message_id", status=409)
            in_reply_to = internet_message_id(ids[0])
            if in_reply_to is None:
                raise ProviderError("account_source_invalid_message_id", status=409)
            references = [value for value in (internet_message_id(item) for item in _bare_ids(headers.get("references", "")))
                if value is not None]
            thread_id = parent["threadId"]
        content = self.account_mime(action, body, attachments, message_id=self.message_id_for(action.request_id),
            in_reply_to=in_reply_to, references=references)
        message = {"raw": base64.urlsafe_b64encode(content).decode()}
        if thread_id:
            message["threadId"] = thread_id
        return message

    def _draft_view(self, draft, previous=None):
        message = draft.get("message") if isinstance(draft.get("message"), dict) else {}
        if not isinstance(draft.get("id"), str) or not isinstance(message.get("id"), str):
            raise ProviderError("account_draft_id_missing", uncertain=True)
        state = message.get("historyId")
        if state is None:
            # The create/update answer carries only ids; the draft is saved, so a failed read of its state is not an error.
            try:
                state = self._minimal(message["id"]).get("historyId")
            except ProviderError:
                state = None
        view = {"draft": {"id": draft["id"], "messageId": message["id"], "threadId": message.get("threadId")},
            "expected_state": str(state) if state is not None else None}
        if previous is not None:
            view.update(replaces=previous, old_draft_retained=False)
        return view

    def account_create_draft(self, action):
        message = self._compose(action)
        draft = self._call("POST", "/drafts", body={"message": message}, write=True)
        return self._draft_view(draft)

    def _resolve_draft(self, identity):
        """The Gmail draft id and the draft's message for either a draft id or the message id a search returned."""
        _check(identity, ID, "invalid_account_message_id")
        try:
            draft = self._call("GET", f"/drafts/{identity}", params={"format": "minimal"})
            message = draft.get("message") if isinstance(draft.get("message"), dict) else {}
            if isinstance(draft.get("id"), str) and isinstance(message.get("id"), str):
                return draft["id"], message
        except ProviderError as exc:
            # ASSUMED: a draft id Gmail does not know (a message id, say) answers 404; ``invalid_request`` is accepted too.
            if exc.code not in {"not_found", "invalid_request"}:
                raise
        message = self._minimal(identity)
        if "DRAFT" not in (message.get("labelIds") or []):
            raise ProviderError("account_not_a_draft", status=409)
        token = None
        for _ in range(DRAFT_SCAN_PAGES):
            data = self._call("GET", "/drafts", params=[("maxResults", "100"), *([("pageToken", token)] if token else [])])
            for item in data.get("drafts") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str) and (item.get("message") or {}).get("id") == identity:
                    return item["id"], message
            token = data.get("nextPageToken") if isinstance(data.get("nextPageToken"), str) else None
            if not token:
                break
        raise ProviderError("not_found", status=404)

    def account_update_draft(self, action):
        # Gmail replaces a draft's content in place (same draft id, new message id). There is no conditional write, so the
        # state check below and the write are two requests; a change in between is not detected.
        draft_id, current = self._resolve_draft(action.message_id)
        state = current.get("historyId")
        if state is None:
            state = self._minimal(current["id"]).get("historyId")
        self._expect(state, action.expected_state)
        message = self._compose(action)
        draft = self._call("PUT", f"/drafts/{draft_id}", body={"id": draft_id, "message": message}, write=True)
        return self._draft_view(draft, previous=current["id"])

    def account_find_draft(self, request_id):
        """The draft carrying this request's Message-ID, or None."""
        message_id = self.message_id_for(request_id)
        # ASSUMED: ``drafts.list`` honours ``q`` like the Gmail search box (``rfc822msgid:`` included). Each answer is checked
        # against the request header, so a list that ignored ``q`` can only miss a draft, never return a wrong one.
        data = self._call("GET", "/drafts", params={"q": _msgid_query(message_id), "maxResults": "5"})
        found = []
        for item in data.get("drafts") or []:
            message_ref = item.get("message") if isinstance(item, dict) else None
            if not isinstance(message_ref, dict) or not isinstance(message_ref.get("id"), str):
                continue
            candidate = self._get_message(message_ref["id"], "metadata", ("Message-ID", "X-Qorqut-Request"))
            headers = self._headers(candidate.get("payload") or {})
            if headers.get("x-qorqut-request") == request_id or internet_message_id(headers.get("message-id")) == message_id:
                found.append((item["id"], candidate))
        if len(found) > 1:
            raise ProviderError("account_draft_ambiguous", status=409)
        if not found:
            return None
        draft_id, candidate = found[0]
        if "DRAFT" not in (candidate.get("labelIds") or []):
            raise ProviderError("account_draft_not_draft", status=409)
        return {**self._jmap_like(candidate, bodies=False), "draftId": draft_id}

    # -- sending ---------------------------------------------------------------------------------------------------
    def _verify_draft(self, draft, action):
        """The draft must still be exactly the approved message (the same comparison Fastmail makes before it submits)."""
        expected_body, expected_attachments = self._account_composed_content(action)
        message = draft["message"]
        full = self._jmap_like(message)
        sender_item = (full.get("from") or [{}])[0]
        recipients = {key: [item.get("email", "").lower() for item in full.get(key) or []] for key in ("to", "cc", "bcc")}
        body = self.normalize(full).get("body", {}).get("content", "")
        if ((sender_item.get("email") or "").lower() != action.from_address.lower()
                or (sender_item.get("name") or "") != action.from_name
                or recipients["to"] != [value.lower() for value in action.to]
                or recipients["cc"] != [value.lower() for value in action.cc]
                or recipients["bcc"] != [value.lower() for value in action.bcc]
                or full.get("subject", "") != action.subject or _canonical(body) != _canonical(expected_body)):
            raise ProviderError("account_draft_content_changed", status=409)
        attachments = full.get("attachments") or []
        if len(attachments) != len(expected_attachments):
            raise ProviderError("account_draft_content_changed", status=409)
        for expected, found in zip(expected_attachments, attachments):
            content = self._attachment_bytes(message, found["partId"])
            if (found.get("name") != expected["name"] or (found.get("type") or "").lower() != expected["type"].lower()
                    or len(content) != len(expected["content"])
                    or hashlib.sha256(content).hexdigest() != expected["sha256"]):
                raise ProviderError("account_draft_content_changed", status=409)

    def account_send(self, draft_id, identity_id=None, *, action=None):
        _check(draft_id, ID, "invalid_account_message_id")
        identity = next((item for item in self.account_identities() if item.get("id") == identity_id), None)
        if identity is None or identity.get("bcc") or identity.get("replyTo"):
            raise ProviderError("account_sender_identity_denied", status=403)
        if action is not None and identity.get("email", "").lower() != action.from_address.lower():
            raise ProviderError("account_sender_identity_denied", status=403)
        draft = self._call("GET", f"/drafts/{draft_id}", params={"format": "full"})
        message = draft.get("message") if isinstance(draft.get("message"), dict) else {}
        if draft.get("id") != draft_id or not isinstance(message.get("id"), str):
            raise ProviderError("account_draft_not_found", status=404)
        if "DRAFT" not in (message.get("labelIds") or []):
            raise ProviderError("account_message_is_not_draft", status=409)
        if action is not None:
            self._verify_draft({**draft, "message": message}, action)
        # The one send. Never repeated: not after a 401, not after a lost answer (the caller reconciles through
        # ``account_submission``). Everything above this line only reads.
        sent = self._call("POST", "/drafts/send", body={"id": draft_id}, write=True, retry=False)
        if not isinstance(sent.get("id"), str):
            raise ProviderError("invalid_gmail_response", status=502, uncertain=True)
        return {"submission": {"emailId": sent["id"], "threadId": sent.get("threadId"),
            "labelIds": sent.get("labelIds") or [], "undoStatus": "final"}}

    def _sent_candidates(self, query):
        data = self._call("GET", "/messages", params=[("labelIds", "SENT"), ("q", query), ("maxResults", "10")])
        found = []
        for item in data.get("messages") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                found.append(self._get_message(item["id"], "metadata",
                    ("Message-ID", "X-Qorqut-Request", "From", "To", "Cc", "Bcc")))
        return found

    def account_submission(self, draft_id, *, action=None):
        """Proof that the draft was sent, or None.

        A draft that still exists was NOT sent. A draft that is gone is proven sent only by a message in ``SENT`` that matches
        the frozen action: first by Message-ID (``rfc822msgid:``), then (in case Google rewrites the Message-ID on send) by
        the request header on a recent sent message with the same subject. Draft gone and no match -> no proof.
        """
        _check(draft_id, ID, "invalid_account_message_id")
        try:
            self._call("GET", f"/drafts/{draft_id}", params={"format": "minimal"})
            return None
        except ProviderError as exc:
            if exc.code != "not_found":
                raise
        if action is None:
            return None
        message_id = self.message_id_for(action.request_id)

        def matches(candidates):
            found = []
            for item in candidates:
                headers = self._headers(item.get("payload") or {})
                if (internet_message_id(headers.get("message-id")) == message_id
                        or headers.get("x-qorqut-request") == action.request_id):
                    found.append(item)
            return found
        # ASSUMED: Google keeps the Message-ID and custom headers of API-sent mail; if it rewrites the Message-ID the request
        # header still identifies the message. The draft's creation time is unknown once the draft is gone, so no
        # thread-and-recipients match is attempted: no proof keeps the receipt uncertain, which is the safe side.
        found = matches(self._sent_candidates(_msgid_query(message_id)))
        if not found:
            found = matches(self._sent_candidates(f"in:sent subject:{self._quoted(action.subject)} newer_than:3d"))
        if len(found) > 1:
            raise ProviderError("account_submission_ambiguous", status=409)
        if not found:
            return None
        sent = found[0]
        headers = self._headers(sent.get("payload") or {})
        sender = [item["email"].lower() for item in _addresses(headers.get("from"))]
        to = sorted(item["email"].lower() for item in _addresses(headers.get("to")))
        cc = sorted(item["email"].lower() for item in _addresses(headers.get("cc")))
        # ASSUMED: the sender's own Sent copy keeps the Bcc header; when it does not, only To and Cc are compared.
        bcc = sorted(item["email"].lower() for item in _addresses(headers.get("bcc"))) if "bcc" in headers else None
        if (sender != [action.from_address.lower()] or to != sorted(value.lower() for value in action.to)
                or cc != sorted(value.lower() for value in action.cc)
                or (bcc is not None and bcc != sorted(value.lower() for value in action.bcc))):
            raise ProviderError("account_submission_envelope_changed", status=409)
        return {"emailId": sent["id"], "threadId": sent.get("threadId"), "undoStatus": "final",
            "internetMessageId": internet_message_id(headers.get("message-id"))}

    # -- arrivals --------------------------------------------------------------------------------------------------
    def account_arrivals(self, cursor):
        """Mail that arrived in the inbox after ``cursor`` (a Gmail ``historyId``); None starts from now with no items.

        Reads ``history.list`` (``messageAdded`` for the ``INBOX`` label), keeps messages that landed in ``INBOX`` and were not
        sent or drafted by the account, de-duplicates, and reads sender, subject and date of each. A cursor Google no longer
        knows (HTTP 404) or one that is not a history id returns the current position and no items. At most
        ``ARRIVAL_BATCH`` messages are read per call, cut at a history record, and the cursor stops there so the rest comes next.
        """
        if cursor is None or not isinstance(cursor, str) or not cursor.isdigit():
            return {"cursor": self._profile()["historyId"], "items": []}
        records, token, latest = [], None, None
        try:
            while True:
                params = [("startHistoryId", cursor), ("historyTypes", "messageAdded"), ("labelId", "INBOX"),
                    ("maxResults", str(LIST_PAGE)), *([("pageToken", token)] if token else [])]
                data = self._call("GET", "/history", params=params)
                records.extend(item for item in data.get("history") or [] if isinstance(item, dict))
                latest = str(data["historyId"]) if isinstance(data.get("historyId"), (str, int)) else latest
                token = data.get("nextPageToken") if isinstance(data.get("nextPageToken"), str) else None
                if not token:
                    break
        except ProviderError as exc:
            if exc.code != "not_found":
                raise
            return {"cursor": self._profile()["historyId"], "items": []}
        chosen, seen, next_cursor, complete = [], set(), cursor, True
        for record in records:
            fresh = []
            for added in record.get("messagesAdded") or []:
                message = added.get("message") if isinstance(added, dict) else None
                if not isinstance(message, dict) or not isinstance(message.get("id"), str) or message["id"] in seen:
                    continue
                labels = set(message.get("labelIds") or [])
                if "INBOX" in labels and not labels & {"SENT", "DRAFT"}:
                    seen.add(message["id"])
                    fresh.append(message["id"])
            if len(chosen) >= ARRIVAL_BATCH:
                complete = False
                break
            chosen.extend(fresh)
            if isinstance(record.get("id"), (str, int)):
                next_cursor = str(record["id"])
        if complete and latest is not None:
            next_cursor = latest
        items = []
        for identity in chosen:
            try:
                message = self._get_message(identity, "metadata", ("From", "Subject"))
            except ProviderError as exc:
                if exc.code in {"not_found", "account_message_not_found"}:
                    continue  # deleted before it could be read
                raise
            headers = self._headers(message.get("payload") or {})
            items.append({"message_id": identity, "thread_id": message["threadId"],
                "sender": _clean(_text_header(headers.get("from", "")))[:ARRIVAL_SENDER_LIMIT],
                "subject": _clean(_text_header(headers.get("subject", "")))[:ARRIVAL_SUBJECT_LIMIT],
                "received_at": _iso_millis(message.get("internalDate"))})
        return {"cursor": next_cursor, "items": items}

