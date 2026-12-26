import base64
import codecs
import re
import threading
from datetime import datetime, timezone
from email.policy import default
from email.utils import getaddresses, parsedate_to_datetime
from urllib.parse import quote

import httpx

from ._message_shape import REQUEST_HEADER, internet_message_id, normalize_message
from .fastmail import (AccountComposer, ProviderError, account_message_id, is_catalog, json_object, lowered, one_line,
    retry_seconds)
from .google_token import GMAIL_SCOPE, GoogleToken
from .models import MAX_MESSAGE_BYTES, compact, digest_of

API = "https://gmail.googleapis.com/gmail/v1/users/me"
READ_BODY_BYTES = 128 * 1024
FETCHED_BODY_BYTES = 1024 * 1024
LIST_PAGE = 500
ARRIVAL_BATCH = 100
# Folders are labels, shown in this order; ARCHIVE is no label but every message with none of PLACES.
ARCHIVE = "ARCHIVE"
SYSTEM_FOLDERS = {"INBOX": ("Inbox", "inbox"), ARCHIVE: ("Archive", "archive"), "SENT": ("Sent", "sent"),
    "DRAFT": ("Drafts", "drafts"), "SPAM": ("Spam", "junk"), "TRASH": ("Trash", "trash"), "STARRED": ("Starred", "flagged"),
    "IMPORTANT": ("Important", "important"),
    **{"CATEGORY_" + name.upper(): (name, None) for name in ("Forums", "Personal", "Promotions", "Social", "Updates")}}
PLACES = {"INBOX", "SENT", "DRAFT", "TRASH", "SPAM"}
ARCHIVE_QUERY = "-in:inbox -in:sent -in:drafts -in:trash -in:spam -in:chats"
ID = "[A-Za-z0-9_-]{1,255}"
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "RATE_LIMIT_EXCEEDED", "RESOURCE_EXHAUSTED",
    "quotaExceeded"}


def checked(value, code, pattern=ID):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ProviderError(code, status=400)
    return value


def aware(moment):
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def utc_text(read, value):
    try:
        return aware(read(value)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return None


def received(message):
    return utc_text(lambda millis: datetime.fromtimestamp(int(millis) / 1000, timezone.utc), message.get("internalDate"))


def decoded_header(value):
    value = " ".join((value or "").split())
    try:
        return str(default.header_factory("subject", value))
    except Exception:  # A malformed header is shown as it arrived.
        return value


def header_people(value):
    value = " ".join((value or "").split())
    try:
        people = [(item.display_name, item.addr_spec) for group in default.header_factory("to", value).groups
            for item in group.addresses]
    except Exception:
        people = getaddresses([value])
    return [{"name": name, "email": email} for name, email in people if email]


def header_ids(value):
    """Message ids without their angle brackets, as JMAP lists them."""
    value = value or ""
    return re.findall(r"<([^<>\s]+)>", value) or [item for item in value.split() if "@" in item]


def base64_bytes(data):
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (TypeError, ValueError):
        raise ProviderError("invalid_gmail_response", status=502) from None


def part_headers(part):
    found = {}
    for item in part.get("headers") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
            found.setdefault(item["name"].lower(), re.sub(r"\r?\n[ \t]+", " ", item["value"]).strip())
    return found


def media_type(part):
    return (part.get("mimeType") or "").lower()


def leaves(part):
    children = part.get("parts")
    if children and media_type(part) != "message/rfc822":
        for child in children:
            yield from leaves(child)
    elif not media_type(part).startswith("multipart/"):
        yield part


def part_key(part):
    # Google's attachmentId changes between reads, the part number does not.
    return part.get("partId") or "root"


def disposition(headers):
    return headers.get("content-disposition", "").split(";", 1)[0].strip().lower()


def is_body(part, headers):
    return not part.get("filename") and disposition(headers) != "attachment" and media_type(part) in {"text/plain", "text/html"}


def decode_text(data, headers):
    """(text, whether it had to be guessed)"""
    match = re.search(r"charset\s*=\s*\"?([\w.:-]+)", headers.get("content-type", ""), re.IGNORECASE | re.ASCII)
    try:
        charset = codecs.lookup(match[1]).name if match else "utf-8"
    except LookupError:
        charset = "utf-8"
    try:
        return data.decode(charset), False
    except (UnicodeError, LookupError):
        return data.decode("utf-8", "replace"), True


def quoted(value):
    return '"' + " ".join(str(value).replace('"', " ").split()) + '"'


def address_term(field, value):
    plain = re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_{}|~@-]+", value)
    return f"{field}:{value if plain else quoted(value)}"


def next_page(data):
    token = data.get("nextPageToken")
    return token if isinstance(token, str) else None


def message_of(draft):
    return draft["message"] if isinstance(draft.get("message"), dict) else {}


class Gmail(AccountComposer):
    account_mime = AccountComposer.account_mime  # The external contract names it on this class.

    def __init__(self, account_id, address, client_id, client_secret, refresh_token, *, transport=None, timeout=30):
        if not isinstance(address, str) or not re.fullmatch("[^@]+@[^@]+", address, re.DOTALL):
            raise ProviderError("invalid_gmail_account", status=400)
        self.account_id, self.address = checked(account_id, "invalid_gmail_account"), address.strip().lower()
        self.client = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False, trust_env=False)
        try:
            self._token = GoogleToken(client_id, client_secret, refresh_token, client=self.client)
        except ProviderError:
            self.client.close()
            raise
        self.clock = lambda: datetime.now(timezone.utc)
        self._session, self._session_lock = None, threading.Lock()

    def __repr__(self):
        return f"Gmail(account_id={self.account_id!r})"

    def close(self):
        self.client.close()

    # Transport

    def _call(self, method, path, *, params=None, body=None, write=False, retry=True):
        """write marks a lost or unreadable answer as uncertain; retry repeats the request once after a 401."""
        token, data = self._token.token(), bytearray()
        try:
            with self.client.stream(method, API + path, params=params, json=body,
                    headers={"Authorization": "Bearer " + token}) as response:
                for chunk in response.iter_bytes():
                    data += chunk
                    if len(data) > 2 * MAX_MESSAGE_BYTES:
                        raise ProviderError("gmail_response_too_large", status=502, uncertain=write)
        except httpx.HTTPError:
            raise ProviderError("unavailable", status=503, uncertain=write) from None
        if response.status_code == 401 and retry:
            self._token.invalidate(token)
            return self._call(method, path, params=params, body=body, write=write, retry=False)
        if not response.is_success:
            raise self._failure(response, data, write)
        result = json_object(data) if data else {}
        if result is None:
            raise ProviderError("invalid_gmail_response", status=502, uncertain=write)
        return result

    @staticmethod
    def _failure(response, data, write):
        """The ProviderError of a refusal; of Google's own words only a short reason name is kept."""
        status = response.status_code
        error = (json_object(data) or {}).get("error") if len(data) <= 16 * 1024 else None
        error = error if isinstance(error, dict) else {}
        listed = [item.get("reason") for key in ("errors", "details") for item in error.get(key) or [] if isinstance(item, dict)]
        reasons = [value for value in (*listed, error.get("status"))
            if isinstance(value, str) and re.fullmatch("[A-Za-z_]{1,60}", value)]
        found = set(reasons)
        for applies, code, shown in (
                (status == 401 or found & {"authError", "invalid_grant"}, "reconnect_required", 401),
                (found & {"accessNotConfigured", "SERVICE_DISABLED"}, "gmail_api_not_enabled", 403),
                (found & {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}, "scope_missing", 403),
                (status == 429 or found & RATE_REASONS, "rate_limited", 429),
                (status == 404, "not_found", 404),
                (status >= 500, "unavailable", 503),
                (400 <= status < 500, {400: "invalid_request", 403: "forbidden", 409: "conflict"}.get(status, "request_rejected"),
                    status),
                (True, "request_rejected", 502)):
            if applies:
                break
        # Only a complete 4xx answer proves that a write had no effect.
        return ProviderError(code, status=shown, uncertain=write and shown in {502, 503},
            retry_after=retry_seconds(response) if code in {"rate_limited", "unavailable"} else None,
            detail={"type": reasons[0]} if reasons else None)

    # Account

    def _profile(self):
        profile = self._call("GET", "/profile")
        if not isinstance(profile.get("emailAddress"), str) or not isinstance(profile.get("historyId"), (str, int)):
            raise ProviderError("invalid_gmail_response", status=502)
        return profile["emailAddress"].lower(), str(profile["historyId"])

    def session(self):
        with self._session_lock:
            if self._session is None:
                if self._profile()[0] != self.address:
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

    def account_identities(self):
        entries = self._call("GET", "/settings/sendAs").get("sendAs")
        if not isinstance(entries, list) or not all(isinstance(item, dict) and isinstance(item.get("sendAsEmail"), str)
                and item["sendAsEmail"] for item in entries):
            raise ProviderError("invalid_account_identity_catalog", status=502)
        found = []
        for item in entries:
            email, reply_to = item["sendAsEmail"], item.get("replyToAddress")
            if item.get("verificationStatus") in {None, "accepted"}:
                found.append({"id": email, "name": item.get("displayName") or "", "email": email,
                    "replyTo": [{"name": "", "email": reply_to}] if isinstance(reply_to, str) and reply_to else None,
                    "bcc": None, "isPrimary": bool(item.get("isPrimary")), "isDefault": bool(item.get("isDefault"))})
        found.sort(key=lambda item: not item["isPrimary"])
        if found and not any(item["isDefault"] for item in found):
            found[0]["isDefault"] = True
        return found

    # Folders

    @staticmethod
    def _folder_view(label, order=0):
        identity, user = label["id"], label.get("type") == "user"
        name, role = SYSTEM_FOLDERS.get(identity) or (str(label.get("name") or identity), None)
        writable = identity not in {"SENT", "DRAFT", ARCHIVE}
        return {"id": identity, "name": name, "parentId": None, "role": role, "sortOrder": order, "isSubscribed": True,
            "type": "user" if user else "virtual" if identity == ARCHIVE else "system",
            "myRights": {"mayReadItems": True, "mayAddItems": writable, "mayRemoveItems": writable, "mayRename": user,
                "mayDelete": user}}

    def account_folder_catalog(self):
        labels = self._call("GET", "/labels").get("labels")
        if not is_catalog(labels):
            raise ProviderError("invalid_account_folder_catalog", status=502)
        known = {**{item["id"]: item for item in labels}, ARCHIVE: {"id": ARCHIVE}}
        users = sorted((item for item in known.values() if item.get("type") == "user"),
            key=lambda item: (str(item.get("name") or item["id"]).lower(), item["id"]))
        folders = [self._folder_view(label, order) for order, label in
            enumerate([*(known[key] for key in SYSTEM_FOLDERS if key in known), *users])]
        return {"state": digest_of(compact(sorted((item["id"], item["name"]) for item in folders))), "folders": folders}

    def account_folders(self):
        return self.account_folder_catalog()["folders"]

    @staticmethod
    def _expect(current, expected):
        # Gmail has no conditional write: a change between this check and the write goes unnoticed.
        if expected is not None and str(current) != str(expected):
            raise ProviderError("jmap_stateMismatch", status=400)

    @staticmethod
    def _user_folder(catalog, folder_id, protected=()):
        folder = next((item for item in catalog["folders"] if item["id"] == folder_id), None)
        if folder is None:
            raise ProviderError("account_folder_not_found", status=404)
        if folder_id in protected or folder["type"] != "user":
            raise ProviderError("account_protected_folder", status=409)
        return folder

    def account_create_folder(self, name, *, parent_id=None):
        if parent_id:
            name = self._user_folder(self.account_folder_catalog(), parent_id)["name"] + "/" + name
        label = self._call("POST", "/labels", body={"name": name, "labelListVisibility": "labelShow",
            "messageListVisibility": "show"}, write=True)
        if not isinstance(label.get("id"), str):
            raise ProviderError("missing_gmail_created_id", uncertain=True)
        return {"folder": self._folder_view({**label, "type": "user"}), "provider": {"id": label["id"]}}

    def _change_folder(self, method, folder_id, expected_state, protected, body=None):
        checked(folder_id, "invalid_account_folder_id")
        catalog = self.account_folder_catalog()
        self._user_folder(catalog, folder_id, protected)
        self._expect(catalog["state"], expected_state)
        self._call(method, "/labels/" + folder_id, body=body, write=True)
        return {"folder_id": folder_id, "provider": {"id": folder_id}}

    def account_rename_folder(self, folder_id, name, *, expected_state=None, protected=()):
        return {**self._change_folder("PATCH", folder_id, expected_state, protected, {"name": name}), "name": name}

    def account_delete_folder(self, folder_id, *, expected_state=None, protected=()):
        return self._change_folder("DELETE", folder_id, expected_state, protected)

    # Reading

    def _get_message(self, identity, form="full", headers=()):
        checked(identity, "invalid_account_message_id")
        message = self._call("GET", "/messages/" + identity,
            params=[("format", form), *(("metadataHeaders", name) for name in headers)])
        if message.get("id") != identity or not isinstance(message.get("threadId"), str):
            raise ProviderError("account_message_not_found", status=404)
        return message

    def _part_bytes(self, message, part):
        body = part.get("body") or {}
        if body.get("data") is None and isinstance(body.get("attachmentId"), str) and body["attachmentId"]:
            body = self._call("GET", f"/messages/{message['id']}/attachments/{quote(body['attachmentId'], safe='')}")
            return base64_bytes(body.get("data"))
        return base64_bytes(body["data"]) if body.get("data") is not None else b""

    def _body_value(self, message, part, headers):
        body = part.get("body") or {}
        if body.get("data") is None and (body.get("size") or 0) > FETCHED_BODY_BYTES:
            return {"value": "", "isTruncated": True, "isEncodingProblem": False}
        text, problem = decode_text(self._part_bytes(message, part), headers)
        encoded = text.encode()
        if len(encoded) > READ_BODY_BYTES:
            text = encoded[:READ_BODY_BYTES].decode(errors="ignore")
        return {"value": text, "isTruncated": len(encoded) > READ_BODY_BYTES, "isEncodingProblem": problem}

    def _jmap_like(self, message, *, bodies=True):
        """A Gmail message as the JMAP Email object that Fastmail would give."""
        payload = message.get("payload") or {}
        headers = part_headers(payload)
        labels = [item for item in message.get("labelIds") or [] if isinstance(item, str)]
        boxes = [item for item in labels if item not in {"UNREAD", "CHAT"}] + ([] if PLACES & set(labels) else [ARCHIVE])
        flags = [name for name, held in (("$seen", "UNREAD" not in labels), ("$flagged", "STARRED" in labels),
            ("$draft", "DRAFT" in labels)) if held]
        content, values, attachments = {"text/plain": [], "text/html": []}, {}, []
        for part in leaves(payload):
            key, kind, own = part_key(part), media_type(part), part_headers(part)
            if is_body(part, own):
                content[kind].append({"partId": key, "type": kind})
                if bodies:
                    values[key] = self._body_value(message, part, own)
            else:
                shown = disposition(own)
                attachments.append({"partId": key, "blobId": key, "name": part.get("filename") or "attachment",
                    "type": kind or "application/octet-stream", "size": (part.get("body") or {}).get("size") or 0,
                    "disposition": "attachment" if shown not in {"", "inline"} else shown or None})
        return {"id": message["id"], "threadId": message["threadId"], "historyId": str(message.get("historyId") or ""),
            "mailboxIds": dict.fromkeys(boxes, True),
            "keywords": dict.fromkeys([*flags, *(item for item in labels if re.fullmatch("Label_[0-9]+", item))], True),
            "messageId": header_ids(headers.get("message-id"))[:1], "inReplyTo": header_ids(headers.get("in-reply-to")),
            "references": header_ids(headers.get("references")),
            **{key: header_people(headers.get(key)) for key in ("from", "to", "cc", "bcc")},
            "replyTo": header_people(headers.get("reply-to")), "subject": decoded_header(headers.get("subject")),
            "sentAt": utc_text(parsedate_to_datetime, headers.get("date")), "receivedAt": received(message),
            "hasAttachment": bool(attachments), "textBody": content["text/plain"], "htmlBody": content["text/html"],
            "bodyValues": values, "attachments": attachments, REQUEST_HEADER: headers.get("x-qorqut-request")}

    @staticmethod
    def normalize(raw):
        return normalize_message(raw, REQUEST_HEADER)

    def account_message(self, identity, *, body=True):
        # Without the body Gmail is asked for the headers alone, so no content is fetched at all.
        raw = self._jmap_like(self._get_message(identity, "full" if body else "metadata"), bodies=body)
        if not body:
            raw.update(textBody=[], htmlBody=[], attachments=[])
        return {"message": self.normalize(raw), "expected_state": raw["historyId"] or None}

    def account_raw(self, identity, *, metadata=False):
        return self._jmap_like(self._get_message(identity), bodies=not metadata)

    def _attachment_bytes(self, message, key):
        part = next((item for item in leaves(message.get("payload") or {}) if part_key(item) == key), None)
        if part is None or is_body(part, part_headers(part)):
            raise ProviderError("account_attachment_not_found", status=404)
        content = self._part_bytes(message, part)
        if len(content) > MAX_MESSAGE_BYTES:
            raise ProviderError("gmail_response_too_large", status=502)
        return content

    def account_attachment(self, identity, attachment_id):
        checked(attachment_id, "invalid_account_attachment_id", r"root|[0-9]+(\.[0-9]+)*")
        return self._attachment_bytes(self._get_message(identity), attachment_id)

    def _open(self, message):
        message = self._get_message(message) if isinstance(message, str) else message
        return self._jmap_like(message), lambda part: self._attachment_bytes(message, part["partId"])

    def account_thread(self, identity, *, limit=50, position=0):
        checked(identity, "invalid_account_thread_page")
        if not 1 <= limit <= 100 or position < 0:
            raise ProviderError("invalid_account_thread_page", status=400)
        thread = self._call("GET", "/threads/" + identity, params={"format": "minimal"})
        if thread.get("id") != identity or not is_catalog(thread.get("messages")):
            raise ProviderError("account_thread_not_found", status=404)
        ids = [item["id"] for item in thread["messages"]]
        return {"id": identity, "emailIds": ids[position:position + limit], "position": position, "total": len(ids),
            "has_more": position + limit < len(ids)}

    # Search

    @staticmethod
    def _search_query(params):
        """The search as (Gmail query terms, label ids)."""
        terms, labels = [], []
        for key, value in params.items():
            value = str(value)
            if key == "q":
                terms.append(value)
            elif key in {"from", "to"}:
                terms.append(address_term(key, value))
            elif key == "correspondent":
                # Mail the address sent, or mail this account sent to it. Trash and spam stay out of a search by
                # themselves; drafts have to be named.
                # ASSUMED: ``{a b}`` is Gmail's "a or b" and ``(a b)`` its "a and b", and the two nest as written here
                # (its search help names both; its API reference is silent).
                copied = " ".join(address_term(field, value) for field in ("to", "cc", "bcc"))
                terms.append("{" + address_term("from", value) + " (in:sent {" + copied + "})} -in:drafts")
            elif key == "subject":
                terms.append("subject:" + quoted(value))
            elif key == "in_mailbox" and value == ARCHIVE:
                terms.append(ARCHIVE_QUERY)
            elif key == "in_mailbox":
                labels.append(checked(value, "invalid_account_search_folder"))
            elif key == "has_keyword" and value == "$seen":
                terms.append("-is:unread")
            elif key == "has_keyword" and value in {"$flagged", "$draft"}:
                labels.append({"$flagged": "STARRED", "$draft": "DRAFT"}[value])
            elif key == "has_keyword" and value.startswith("$"):
                raise ProviderError("not_supported", status=501)
            elif key == "has_keyword":
                labels.append(checked(value, "invalid_account_search_keyword"))
            elif key in {"before", "after"}:
                try:
                    moment = aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
                except ValueError:
                    raise ProviderError("invalid_account_search_date", status=400) from None
                terms.append(f"{key}:{int(moment.timestamp())}")
        return " ".join(terms), labels

    def account_search(self, params, *, limit=50, position=0):
        if not 1 <= limit <= 100 or not 0 <= position <= 10_000:
            raise ProviderError("invalid_account_search_page", status=400)
        query, labels = self._search_query(params)
        wanted = [("labelIds", label) for label in labels]
        if query:
            wanted.append(("q", query))
        if params.get("in_mailbox") in {"TRASH", "SPAM"}:
            wanted.append(("includeSpamTrash", "true"))
        # Gmail pages by token: what lies before position has to be listed and dropped.
        ids, skip, token, estimate = [], position, None, 0
        for _ in range(40):
            data = self._call("GET", "/messages", params=[("maxResults", str(min(LIST_PAGE, skip + limit - len(ids)))), *wanted,
                *([("pageToken", token)] if token else [])])
            listed = data.get("messages") or []
            if not is_catalog(listed):
                raise ProviderError("invalid_account_search_response", status=502)
            ids += [item["id"] for item in listed[skip:]]
            skip -= min(skip, len(listed))
            if isinstance(data.get("resultSizeEstimate"), int):
                estimate = data["resultSizeEstimate"]
            token = next_page(data)
            if len(ids) >= limit or not token:
                break
        total = position - skip + min(len(ids), limit)
        result = {"ids": ids[:limit], "position": position, "total": total, "query_state": None}
        if token or len(ids) > limit:
            result.update(total=max(estimate, total + 1), total_estimated=True)
        return result

    # Changes

    def account_update_message(self, identity, action, *, expected_state=None):
        if action.answered is not None:
            raise ProviderError("not_supported", status=501)
        message = self._get_message(identity, "minimal")
        self._expect(message.get("historyId"), expected_state)
        labels, add, remove = set(message.get("labelIds") or []), [], []
        for value, label, held_when in ((action.seen, "UNREAD", False), (action.flagged, "STARRED", True)):
            if value is not None:
                (add if value == held_when else remove).append(label)
        destination, trash = action.move_to_folder_id, action.trash is True
        if action.add_keywords or action.remove_keywords or destination:
            folders = {item["id"]: item for item in self.account_folders()}
            if any(folders.get(keyword, {}).get("type") != "user" for keyword in (*action.add_keywords, *action.remove_keywords)):
                raise ProviderError("account_label_not_found", status=404)
            add += action.add_keywords
            remove += action.remove_keywords
            if destination == "TRASH":
                trash = True
            elif destination:
                if destination not in folders:
                    raise ProviderError("account_folder_not_found", status=404)
                if destination != ARCHIVE:
                    if not folders[destination]["myRights"]["mayAddItems"]:
                        raise ProviderError("account_folder_write_denied", status=403)
                    add.append(destination)
                if destination != "INBOX":
                    remove.append("INBOX")
        add = [item for item in dict.fromkeys(add) if item not in labels]
        remove = [item for item in dict.fromkeys(remove) if item in labels]
        if action.restore is True and "TRASH" in labels:
            message = self._call("POST", f"/messages/{identity}/untrash", write=True)
        if add or remove:
            message = self._call("POST", f"/messages/{identity}/modify", write=True,
                body={"addLabelIds": add, "removeLabelIds": remove})
        if trash and "TRASH" not in labels:
            message = self._call("POST", f"/messages/{identity}/trash", write=True)
        return {"message_id": identity, "provider": {"id": identity, "threadId": message.get("threadId"),
            "labelIds": message.get("labelIds") or []}}

    def account_delete_message(self, identity, *, expected_state=None):
        raise ProviderError("not_supported", status=501)

    # Drafts

    def message_id_for(self, request_id):
        # The account's own domain: a lookup knows only the request, not the sender of the message.
        return account_message_id(self.account_id, request_id, self.address)

    @staticmethod
    def _mime_problem(content, *approved):
        if len(content) > MAX_MESSAGE_BYTES:
            raise ProviderError("account_message_too_large", status=413)
        return AccountComposer._mime_problem(content, *approved)

    def _compose(self, action):
        self._sender_identity(action)
        body, attachments = self._composed(action)
        reply, thread = {}, {}
        if action.reply_message_id:
            parent = self._get_message(action.reply_message_id, "metadata", ("Message-ID", "References", "In-Reply-To"))
            headers = part_headers(parent.get("payload") or {})
            reply = self._reply_headers({"messageId": header_ids(headers.get("message-id")),
                "references": header_ids(headers.get("references"))})
            thread = {"threadId": parent["threadId"]}
        content = self.account_mime(action, body, attachments, message_id=self.message_id_for(action.request_id), **reply)
        return {"raw": base64.urlsafe_b64encode(content).decode(), **thread}

    def _draft_view(self, draft):
        message = message_of(draft)
        if not isinstance(draft.get("id"), str) or not isinstance(message.get("id"), str):
            raise ProviderError("account_draft_id_missing", uncertain=True)
        state = message.get("historyId")
        if state is None:
            try:
                state = self._get_message(message["id"], "minimal").get("historyId")
            except ProviderError:
                pass  # The draft is saved all the same.
        return {"draft": {"id": draft["id"], "messageId": message["id"], "threadId": message.get("threadId")},
            "expected_state": None if state is None else str(state)}

    def account_create_draft(self, action):
        return self._draft_view(self._call("POST", "/drafts", body={"message": self._compose(action)}, write=True))

    def _resolve_draft(self, identity):
        """(draft id, message) for a draft id or for the message id that a search returned."""
        checked(identity, "invalid_account_message_id")
        try:
            draft = self._call("GET", "/drafts/" + identity, params={"format": "minimal"})
            if isinstance(draft.get("id"), str) and isinstance(message_of(draft).get("id"), str):
                return draft["id"], draft["message"]
        except ProviderError as exc:
            if exc.code not in {"not_found", "invalid_request"}:
                raise
        message = self._get_message(identity, "minimal")
        if "DRAFT" not in (message.get("labelIds") or []):
            raise ProviderError("account_not_a_draft", status=409)
        page = {}
        for _ in range(5):
            data = self._call("GET", "/drafts", params={"maxResults": "100", **page})
            if identity in (drafts := self._listed_drafts(data)):
                return drafts[identity], message
            if not (token := next_page(data)):
                break
            page = {"pageToken": token}
        raise ProviderError("not_found", status=404)

    @staticmethod
    def _listed_drafts(data):
        """The draft id by message id."""
        return {message_of(item)["id"]: item["id"] for item in data.get("drafts") or [] if isinstance(item, dict)
            and isinstance(item.get("id"), str) and isinstance(message_of(item).get("id"), str)}

    def account_update_draft(self, action):
        draft_id, current = self._resolve_draft(action.message_id)
        state = current.get("historyId")
        if state is None:
            state = self._get_message(current["id"], "minimal").get("historyId")
        self._expect(state, action.expected_state)
        draft = self._call("PUT", "/drafts/" + draft_id, body={"id": draft_id, "message": self._compose(action)}, write=True)
        return {**self._draft_view(draft), "replaces": current["id"], "old_draft_retained": False}

    def _of_request(self, identities, request_id, *more_headers):
        """The messages among these that carry this request's Message-ID or request header, as metadata."""
        message_id, found = self.message_id_for(request_id), []
        for identity in identities:
            message = self._get_message(identity, "metadata", ("Message-ID", "X-Qorqut-Request", *more_headers))
            headers = part_headers(message.get("payload") or {})
            if headers.get("x-qorqut-request") == request_id or internet_message_id(headers.get("message-id")) == message_id:
                found.append(message)
        return found

    def _message_id_query(self, request_id):
        return "rfc822msgid:" + self.message_id_for(request_id).strip("<>")

    def account_find_draft(self, request_id):
        drafts = self._listed_drafts(self._call("GET", "/drafts",
            params={"q": self._message_id_query(request_id), "maxResults": "5"}))
        found = self._of_request(drafts, request_id)
        if len(found) > 1:
            raise ProviderError("account_draft_ambiguous", status=409)
        if not found:
            return None
        if "DRAFT" not in (found[0].get("labelIds") or []):
            raise ProviderError("account_draft_not_draft", status=409)
        return {**self._jmap_like(found[0], bodies=False), "draftId": drafts[found[0]["id"]]}

    # Sending

    def _draft_matches(self, message, action):
        body, attachments = self._composed(action)
        raw, read = self._open(message)
        return self._text_matches(raw, action, body) and len(raw["attachments"]) == len(attachments) and all(
            (part["name"], part["type"], digest_of(read(part))) == (item["name"], item["type"].lower(), item["sha256"])
            for part, item in zip(raw["attachments"], attachments))

    def account_send(self, draft_id, identity_id=None, *, action=None):
        checked(draft_id, "invalid_account_message_id")
        self._submission_identity(identity_id, action)
        draft = self._call("GET", "/drafts/" + draft_id, params={"format": "full"})
        message = message_of(draft)
        if draft.get("id") != draft_id or not isinstance(message.get("id"), str):
            raise ProviderError("account_draft_not_found", status=404)
        if "DRAFT" not in (message.get("labelIds") or []):
            raise ProviderError("account_message_is_not_draft", status=409)
        if action is not None and not self._draft_matches(message, action):
            raise ProviderError("account_draft_content_changed", status=409)
        # Never repeated, not even after a 401: account_submission settles a lost answer.
        sent = self._call("POST", "/drafts/send", body={"id": draft_id}, write=True, retry=False)
        if not isinstance(sent.get("id"), str):
            raise ProviderError("invalid_gmail_response", status=502, uncertain=True)
        return {"submission": {"emailId": sent["id"], "threadId": sent.get("threadId"), "labelIds": sent.get("labelIds") or [],
            "undoStatus": "final"}}

    def account_submission(self, draft_id, *, action=None):
        """The sent message of an approved action, or None without proof: while the draft exists it was not sent."""
        checked(draft_id, "invalid_account_message_id")
        try:
            self._call("GET", "/drafts/" + draft_id, params={"format": "minimal"})
            return None
        except ProviderError as exc:
            if exc.code != "not_found":
                raise
        if action is None:
            return None
        # The second search is for a message whose Message-ID Google replaced.
        for query in (self._message_id_query(action.request_id), f"in:sent subject:{quoted(action.subject)} newer_than:3d"):
            data = self._call("GET", "/messages", params=[("labelIds", "SENT"), ("q", query), ("maxResults", "10")])
            found = self._of_request([item["id"] for item in data.get("messages") or [] if isinstance(item, dict)
                and isinstance(item.get("id"), str)], action.request_id, "From", "To", "Cc", "Bcc")
            if found:
                break
        else:
            return None
        if len(found) > 1:
            raise ProviderError("account_submission_ambiguous", status=409)
        sent, headers = found[0], part_headers(found[0].get("payload") or {})
        # Google may leave Bcc out of the sent copy.
        if (lowered(header_people(headers.get("from"))) != [action.from_address.lower()]
                or any(sorted(lowered(header_people(headers.get(key)))) != sorted(value.lower() for value in getattr(action, key))
                    for key in ("to", "cc", "bcc") if key != "bcc" or key in headers)):
            raise ProviderError("account_submission_envelope_changed", status=409)
        return {"emailId": sent["id"], "threadId": sent.get("threadId"), "undoStatus": "final",
            "internetMessageId": internet_message_id(headers.get("message-id"))}

    # Arrivals

    def account_arrivals(self, cursor):
        """New inbox mail since cursor, a Gmail history id, as {"cursor", "items"}; one that is missing, malformed or
        forgotten by Google gives the current position alone."""
        if not isinstance(cursor, str) or not cursor.isdigit():
            return {"cursor": self._profile()[1], "items": []}
        records, page, latest = [], [], None
        try:
            while True:
                data = self._call("GET", "/history", params=[("startHistoryId", cursor), ("historyTypes", "messageAdded"),
                    ("labelId", "INBOX"), ("maxResults", str(LIST_PAGE)), *page])
                records += [item for item in data.get("history") or [] if isinstance(item, dict)]
                if isinstance(data.get("historyId"), (str, int)):
                    latest = str(data["historyId"])
                if not (token := next_page(data)):
                    break
                page = [("pageToken", token)]
        except ProviderError as exc:
            if exc.code != "not_found":
                raise
            return {"cursor": self._profile()[1], "items": []}
        chosen = {}
        for record in records:
            if len(chosen) >= ARRIVAL_BATCH:
                break  # The cursor stays at the last whole record, so the rest comes with the next call.
            for added in record.get("messagesAdded") or []:
                message = message_of(added) if isinstance(added, dict) else {}
                labels = set(message.get("labelIds") or [])
                if isinstance(message.get("id"), str) and "INBOX" in labels and not labels & {"SENT", "DRAFT"}:
                    chosen[message["id"]] = None
            if isinstance(record.get("id"), (str, int)):
                cursor = str(record["id"])
        else:
            cursor = latest or cursor
        return {"cursor": cursor, "items": [item for item in map(self._arrival, chosen) if item]}

    def _arrival(self, identity):
        try:
            message = self._get_message(identity, "metadata", ("From", "Subject"))
        except ProviderError as exc:
            if exc.code in {"not_found", "account_message_not_found"}:
                return None  # Deleted in the meantime.
            raise
        headers = part_headers(message.get("payload") or {})
        return {"message_id": identity, "thread_id": message["threadId"],
            "sender": one_line(decoded_header(headers.get("from")), 200) or "",
            "subject": one_line(decoded_header(headers.get("subject")), 300) or "", "received_at": received(message)}
