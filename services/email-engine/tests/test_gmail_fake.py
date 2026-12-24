"""A small in-memory stand-in for Google's token endpoint and the Gmail REST API, behind ``httpx.MockTransport``.

Shared by the ``test_gmail_*.py`` files. Nothing here reaches a network; every value is synthetic (no real key, secret, token,
code or address). It models only what the provider uses: labels, messages (kept as real MIME and shown in Gmail's JSON shape),
drafts, send, history, sendAs and a small search-box evaluator. Failures are injected with ``fail`` / ``drop_connection``.
"""

import base64
import itertools
import json
import re
import unittest
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from urllib.parse import parse_qs, unquote

import httpx

ADDRESS = "owner@example.test"
CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN = "test-client-id", "test-client-secret", "test-refresh-token"
SCOPES = "https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/calendar"


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def mail(sender="Alice <alice@example.test>", to=ADDRESS, subject="Hello", body="Body text", *, html=None, cc=None,
         message_id=None, attachments=(), headers=None, date="Mon, 02 Mar 2026 10:00:00 +0000"):
    """A synthetic ``EmailMessage``. ``attachments`` are ``(filename, content_type, bytes)``."""
    message = EmailMessage()
    message["From"], message["To"], message["Subject"], message["Date"] = sender, to, subject, date
    if cc:
        message["Cc"] = cc
    if message_id:
        message["Message-ID"] = message_id
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    for name, content_type, content in attachments:
        main, sub = content_type.split("/", 1)
        message.add_attachment(content, maintype=main, subtype=sub, filename=name)
    return message


class Call:
    def __init__(self, method, path, params, body):
        self.method, self.path, self.params, self.body = method, path, params, body

    def param(self, name, default=None):
        return (self.params.get(name) or [default])[0]


class FakeGoogle:
    def __init__(self, address=ADDRESS):
        self.address = address
        self.access_token, self.issued, self.expires_in = None, 0, 3599
        self.granted_scope = SCOPES
        self.token_error = None            # (status, {"error": ...}) answered instead of a token
        self.requests = []                 # every Gmail API Call
        self.token_requests = []           # form dicts posted to the token endpoint
        self.rules = []                    # [(matcher, answer)], each used once
        self.ids = itertools.count(1)
        self.history_id = 1000
        self.history_floor = 0
        self.history = []
        self.messages, self.drafts, self.attachments = {}, {}, {}
        self.labels = {"INBOX": ("INBOX", "system"), "SENT": ("SENT", "system"), "DRAFT": ("DRAFT", "system"),
            "TRASH": ("TRASH", "system"), "SPAM": ("SPAM", "system"), "STARRED": ("STARRED", "system"),
            "IMPORTANT": ("IMPORTANT", "system"), "UNREAD": ("UNREAD", "system"), "CHAT": ("CHAT", "system"),
            "CATEGORY_PERSONAL": ("CATEGORY_PERSONAL", "system")}
        self.send_as = [{"sendAsEmail": address, "displayName": "Owner", "isPrimary": True, "isDefault": True}]
        self.rewrite_message_id = False
        self.strip_custom_headers = False
        self.honour_draft_query = True
        self.transport = httpx.MockTransport(self.handle)

    # -- test controls -----------------------------------------------------------------------------------------------
    def fail(self, method, path, status=503, body=None, *, times=1, headers=None):
        """Answer the next ``times`` matching requests with ``status`` instead of serving them."""
        for _ in range(times):
            self.rules.append(((method, path), (status, body if body is not None else {"error": {"code": status}}, headers)))

    def drop_connection(self, method, path, *, times=1):
        for _ in range(times):
            self.rules.append(((method, path), None))

    def lose_answer(self, method, path):
        """The next matching request takes effect, then its answer is lost (a timeout after Google acted)."""
        self.rules.append(((method, path), "after"))

    def revoke_access(self):
        self.access_token = None

    def calls(self, method=None, pattern=None):
        return [item for item in self.requests if (method is None or item.method == method)
            and (pattern is None or re.search(pattern, item.path))]

    def add_label(self, name, label_id=None):
        label_id = label_id or f"Label_{next(self.ids)}"
        self.labels[label_id] = (name, "user")
        return label_id

    def add_message(self, message, labels=("INBOX", "UNREAD"), *, thread=None, internal=1_772_445_600_000):
        message_id = f"m{next(self.ids):04x}"
        self.history_id += 1
        mime = message if isinstance(message, bytes) else message.as_bytes()
        self.messages[message_id] = {"mime": mime, "labels": list(labels), "thread": thread or f"t{next(self.ids):04x}",
            "history": self.history_id, "internal": internal}
        return message_id

    def deliver(self, message, labels=("INBOX", "UNREAD"), **options):
        """New mail arriving: a message plus the ``messageAdded`` history record Gmail would write."""
        message_id = self.add_message(message, labels, **options)
        entry = self.messages[message_id]
        self.history.append({"id": str(entry["history"]), "messagesAdded": [{"message": {"id": message_id,
            "threadId": entry["thread"], "labelIds": list(entry["labels"])}}]})
        return message_id

    def parsed(self, message_id):
        return BytesParser(policy=policy.default).parsebytes(self.messages[message_id]["mime"])

    # -- the transport -------------------------------------------------------------------------------------------------
    def handle(self, request):
        url = request.url
        if url.host == "oauth2.googleapis.com" and url.path == "/token":
            return self.token(request)
        if url.host != "gmail.googleapis.com" or not url.path.startswith("/gmail/v1/users/me"):
            return httpx.Response(404, json={"error": {"code": 404}})
        path = url.path[len("/gmail/v1/users/me"):]
        params = parse_qs(url.query.decode(), keep_blank_values=True)
        body = json.loads(request.content) if request.content else None
        call = Call(request.method, path, params, body)
        self.requests.append(call)
        if self.access_token is None or request.headers.get("Authorization") != "Bearer " + self.access_token:
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED",
                "errors": [{"reason": "authError"}]}})
        lose_answer = False
        for index, (matcher, answer) in enumerate(self.rules):
            if matcher[0] == call.method and re.fullmatch(matcher[1], call.path):
                del self.rules[index]
                if answer is None:
                    raise httpx.ConnectError("injected failure", request=request)
                if answer == "after":
                    lose_answer = True
                    break
                return httpx.Response(answer[0], json=answer[1], headers=answer[2] if len(answer) > 2 else None)
        response = httpx.Response(404, json={"error": {"code": 404, "errors": [{"reason": "notFound"}]}})
        for pattern, method, handler in self.routes():
            found = re.fullmatch(pattern, call.path)
            if found and call.method == method:
                response = handler(call, *[unquote(item) for item in found.groups()])
                break
        if lose_answer:
            raise httpx.ReadError("answer lost after the effect", request=request)
        return response

    def token(self, request):
        form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
        self.token_requests.append(form)
        if self.token_error:
            return httpx.Response(self.token_error[0], json=self.token_error[1])
        if (form.get("client_id"), form.get("client_secret"), form.get("refresh_token"), form.get("grant_type")) != (
                CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, "refresh_token"):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})
        self.issued += 1
        self.access_token = f"test-access-{self.issued}"
        return httpx.Response(200, json={"access_token": self.access_token, "expires_in": self.expires_in,
            "scope": self.granted_scope, "token_type": "Bearer"})

    def routes(self):
        M = r"/messages/([^/]+)"
        return [(r"/profile", "GET", self.profile), (r"/labels", "GET", self.labels_list), (r"/labels", "POST", self.labels_create),
            (r"/labels/([^/]+)", "PATCH", self.labels_patch), (r"/labels/([^/]+)", "DELETE", self.labels_delete),
            (r"/messages", "GET", self.messages_list), (M, "GET", self.messages_get),
            (M + "/modify", "POST", self.messages_modify), (M + "/trash", "POST", self.messages_trash),
            (M + "/untrash", "POST", self.messages_untrash), (M + r"/attachments/([^/]+)", "GET", self.attachments_get),
            (r"/threads/([^/]+)", "GET", self.threads_get), (r"/drafts", "GET", self.drafts_list),
            (r"/drafts", "POST", self.drafts_create), (r"/drafts/send", "POST", self.drafts_send),
            (r"/drafts/([^/]+)", "GET", self.drafts_get), (r"/drafts/([^/]+)", "PUT", self.drafts_update),
            (r"/settings/sendAs", "GET", self.send_as_list), (r"/history", "GET", self.history_list)]

    @staticmethod
    def error(status, reason, message="fixed test text"):
        return httpx.Response(status, json={"error": {"code": status, "message": message, "errors": [{"reason": reason}]}})

    # -- message rendering --------------------------------------------------------------------------------------------
    def part_json(self, message_id, part, part_id, with_body):
        headers = [{"name": name, "value": value} for name, value in part.raw_items()]
        result = {"partId": part_id, "mimeType": part.get_content_type(), "filename": part.get_filename() or "",
            "headers": headers}
        if part.is_multipart():
            result["body"] = {"size": 0}
            result["parts"] = [self.part_json(message_id, child, f"{part_id}.{index}" if part_id else str(index), with_body)
                for index, child in enumerate(part.iter_parts())]
            return result
        content = part.get_payload(decode=True) or b""
        if part.get_filename():
            attachment_id = f"att-{message_id}-{part_id or 'root'}"
            self.attachments[attachment_id] = content
            result["body"] = {"attachmentId": attachment_id, "size": len(content)}
        else:
            result["body"] = {"size": len(content), "data": b64(content)}
        return result

    def render(self, message_id, fmt, wanted=()):
        entry = self.messages[message_id]
        result = {"id": message_id, "threadId": entry["thread"], "labelIds": list(entry["labels"]),
            "historyId": str(entry["history"]), "internalDate": str(entry["internal"]), "sizeEstimate": len(entry["mime"])}
        if fmt == "minimal":
            return result
        message = self.parsed(message_id)
        if fmt == "metadata":
            names = {name.lower() for name in wanted}
            headers = [{"name": name, "value": value} for name, value in message.raw_items()
                if not names or name.lower() in names]
            result["payload"] = {"partId": "", "mimeType": message.get_content_type(), "filename": "", "headers": headers,
                "body": {"size": 0}}
            return result
        result["payload"] = self.part_json(message_id, message, "", True)
        return result

    # -- handlers --------------------------------------------------------------------------------------------------------
    def profile(self, call):
        return httpx.Response(200, json={"emailAddress": self.address, "messagesTotal": len(self.messages),
            "threadsTotal": len(self.messages), "historyId": str(self.history_id)})

    def labels_list(self, call):
        return httpx.Response(200, json={"labels": [{"id": key, "name": name, "type": kind}
            for key, (name, kind) in self.labels.items()]})

    def labels_create(self, call):
        name = call.body["name"]
        if any(item[0] == name for item in self.labels.values()):
            return self.error(409, "duplicate")
        label_id = self.add_label(name)
        return httpx.Response(200, json={"id": label_id, "name": name, "type": "user"})

    def labels_patch(self, call, label_id):
        if label_id not in self.labels:
            return self.error(404, "notFound")
        self.labels[label_id] = (call.body["name"], self.labels[label_id][1])
        return httpx.Response(200, json={"id": label_id, "name": call.body["name"], "type": self.labels[label_id][1]})

    def labels_delete(self, call, label_id):
        if label_id not in self.labels:
            return self.error(404, "notFound")
        del self.labels[label_id]
        for entry in self.messages.values():
            entry["labels"] = [item for item in entry["labels"] if item != label_id]
        return httpx.Response(204)

    def terms(self, query):
        """Words (a quoted part keeps its spaces) and the brackets of groups."""
        found = re.findall(r'[(){}]|(?:"[^"]*"|[^\s(){}"])+', query or "")
        return [item.replace('"', "") for item in found]

    def verdicts(self, message_id, terms, end=None):
        """One verdict for each word or group up to ``end``: ``{}`` asks for any of its members, ``()`` for all."""
        for term in terms:
            if term == end:
                return
            if term in ("{", "("):
                members = list(self.verdicts(message_id, terms, "}" if term == "{" else ")"))
                yield any(members) if term == "{" else all(members)
            else:
                yield self.matches_word(message_id, term)

    def matches(self, message_id, query):
        return all(list(self.verdicts(message_id, iter(self.terms(query)))))

    def matches_word(self, message_id, term):
        entry, message = self.messages[message_id], self.parsed(message_id)
        negative = term.startswith("-")
        key, _, value = term.lstrip("-").partition(":")
        if key == "rfc822msgid":
            ok = str(message["Message-ID"] or "").strip().strip("<>") == value.strip("<>")
        elif key == "subject":
            ok = value.lower() in (message["Subject"] or "").lower()
        elif key in {"from", "to", "cc", "bcc"}:
            ok = value.lower() in str(message[key] or "").lower()
        elif key == "in":
            labels = {"inbox": "INBOX", "sent": "SENT", "drafts": "DRAFT", "trash": "TRASH", "spam": "SPAM"}
            ok = labels.get(value, value.upper()) in entry["labels"]
        elif key == "is":
            ok = value.upper() in entry["labels"]
        elif key in {"after", "before"}:
            stamp = int(value)
            ok = entry["internal"] // 1000 >= stamp if key == "after" else entry["internal"] // 1000 < stamp
        elif key == "newer_than":
            ok = True
        elif value == "":
            ok = key.lower() in (message["Subject"] or "").lower() or key.lower() in str(message.get_body(("plain",)).get_content()).lower()
        else:
            ok = True
        return ok != negative

    def paged(self, call, items, key):
        size, start = int(call.param("maxResults", "100")), int(call.param("pageToken", "0"))
        page = items[start:start + size]
        result = {key: page} if page else {}
        if start + size < len(items):
            result["nextPageToken"] = str(start + size)
        return result

    def messages_list(self, call):
        wanted, hidden = call.params.get("labelIds", []), {"SPAM", "TRASH"}
        ids = [key for key, entry in self.messages.items() if all(label in entry["labels"] for label in wanted)
            and (call.param("includeSpamTrash") == "true" or not hidden & set(entry["labels"]) or hidden & set(wanted))
            and self.matches(key, call.param("q", ""))]
        ids.sort(key=lambda key: (-self.messages[key]["internal"], -int(key[1:], 16)))
        result = self.paged(call, [{"id": key, "threadId": self.messages[key]["thread"]} for key in ids], "messages")
        result["resultSizeEstimate"] = len(ids)
        return httpx.Response(200, json=result)

    def messages_get(self, call, message_id):
        if message_id not in self.messages:
            return self.error(404, "notFound")
        return httpx.Response(200, json=self.render(message_id, call.param("format", "full"), call.params.get("metadataHeaders", [])))

    def touch(self, message_id):
        self.history_id += 1
        self.messages[message_id]["history"] = self.history_id

    def messages_modify(self, call, message_id):
        if message_id not in self.messages:
            return self.error(404, "notFound")
        labels = self.messages[message_id]["labels"]
        for label in call.body.get("addLabelIds", []):
            if label not in self.labels:
                return self.error(400, "invalidArgument")
            if label not in labels:
                labels.append(label)
        for label in call.body.get("removeLabelIds", []):
            if label in labels:
                labels.remove(label)
        self.touch(message_id)
        return httpx.Response(200, json=self.render(message_id, "minimal"))

    def messages_trash(self, call, message_id):
        if message_id not in self.messages:
            return self.error(404, "notFound")
        self.messages[message_id]["labels"] = [item for item in self.messages[message_id]["labels"] if item != "INBOX"] + ["TRASH"]
        self.touch(message_id)
        return httpx.Response(200, json=self.render(message_id, "minimal"))

    def messages_untrash(self, call, message_id):
        if message_id not in self.messages:
            return self.error(404, "notFound")
        self.messages[message_id]["labels"] = [item for item in self.messages[message_id]["labels"] if item != "TRASH"]
        self.touch(message_id)
        return httpx.Response(200, json=self.render(message_id, "minimal"))

    def attachments_get(self, call, message_id, attachment_id):
        if attachment_id not in self.attachments:
            return self.error(404, "notFound")
        content = self.attachments[attachment_id]
        return httpx.Response(200, json={"attachmentId": attachment_id, "size": len(content), "data": b64(content)})

    def threads_get(self, call, thread_id):
        found = [key for key, entry in self.messages.items() if entry["thread"] == thread_id]
        if not found:
            return self.error(404, "notFound")
        return httpx.Response(200, json={"id": thread_id, "historyId": str(self.history_id),
            "messages": [self.render(key, "minimal") for key in found]})

    def send_as_list(self, call):
        return httpx.Response(200, json={"sendAs": self.send_as})

    def history_list(self, call):
        start = int(call.param("startHistoryId", "0"))
        if start < self.history_floor:
            return self.error(404, "notFound")
        label = call.param("labelId")
        records = [item for item in self.history if int(item["id"]) > start and (
            not label or any(label in added["message"]["labelIds"] for added in item["messagesAdded"]))]
        result = self.paged(call, records, "history")
        result["historyId"] = str(self.history_id)
        return httpx.Response(200, json=result)

    # drafts ------------------------------------------------------------------------------------------------------------
    def store_draft(self, call, draft_id=None):
        mime = base64.urlsafe_b64decode(call.body["message"]["raw"] + "==")
        thread = call.body["message"].get("threadId")
        message_id = self.add_message(mime, ("DRAFT",), thread=thread)
        draft_id = draft_id or f"r-{next(self.ids)}"
        self.drafts[draft_id] = message_id
        return draft_id, message_id

    def draft_json(self, draft_id, fmt):
        return {"id": draft_id, "message": self.render(self.drafts[draft_id], fmt)}

    def drafts_create(self, call):
        draft_id, message_id = self.store_draft(call)
        entry = self.messages[message_id]
        return httpx.Response(200, json={"id": draft_id, "message": {"id": message_id, "threadId": entry["thread"],
            "labelIds": ["DRAFT"]}})

    def drafts_update(self, call, draft_id):
        if draft_id not in self.drafts:
            return self.error(404, "notFound")
        del self.messages[self.drafts[draft_id]]
        _, message_id = self.store_draft(call, draft_id)
        return httpx.Response(200, json={"id": draft_id, "message": {"id": message_id,
            "threadId": self.messages[message_id]["thread"], "labelIds": ["DRAFT"]}})

    def drafts_get(self, call, draft_id):
        if draft_id not in self.drafts:
            return self.error(404, "notFound")
        return httpx.Response(200, json=self.draft_json(draft_id, call.param("format", "full")))

    def drafts_list(self, call):
        query = call.param("q", "") if self.honour_draft_query else ""
        found = [{"id": key, "message": {"id": value, "threadId": self.messages[value]["thread"]}}
            for key, value in self.drafts.items() if value in self.messages and self.matches(value, query)]
        return httpx.Response(200, json=self.paged(call, found, "drafts"))

    def drafts_send(self, call):
        draft_id = call.body["id"]
        if draft_id not in self.drafts:
            return self.error(404, "notFound")
        message_id = self.drafts.pop(draft_id)
        entry = self.messages[message_id]
        entry["labels"] = ["SENT"]
        message = self.parsed(message_id)
        if self.rewrite_message_id or self.strip_custom_headers:
            if self.rewrite_message_id:
                del message["Message-ID"]
                message["Message-ID"] = f"<rewritten-{message_id}@mail.example.test>"
            if self.strip_custom_headers:
                del message["X-Qorqut-Request"]
            entry["mime"] = message.as_bytes()
        self.touch(message_id)
        return httpx.Response(200, json={"id": message_id, "threadId": entry["thread"], "labelIds": ["SENT"]})


class FakeSelfTest(unittest.TestCase):
    """The stand-in itself: parts, partIds and attachments come out the way Gmail shapes them."""

    def test_payload_shape(self):
        google = FakeGoogle()
        google.access_token = "t"
        message_id = google.add_message(mail(html="<p>hi</p>", attachments=[("a.txt", "text/plain", b"data")]))
        shown = google.render(message_id, "full")["payload"]
        self.assertEqual(shown["partId"], "")
        self.assertEqual(shown["mimeType"], "multipart/mixed")
        self.assertEqual(shown["parts"][0]["mimeType"], "multipart/alternative")
        self.assertEqual(shown["parts"][1]["partId"], "1")
        self.assertEqual(shown["parts"][1]["filename"], "a.txt")
        self.assertIn("attachmentId", shown["parts"][1]["body"])


if __name__ == "__main__":
    unittest.main()
