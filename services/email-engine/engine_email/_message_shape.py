import re

REQUEST_HEADER = "header:X-Qorqut-Request:asText"


def internet_message_id(value):
    """The id in angle brackets, or None when it is not one well-formed msg-id."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(<)?([^<>\s@]+@[^<>\s@]+)(?(1)>)", value.strip())
    return f"<{match[2]}>" if match else None


def attachment_view(part):
    return {"id": part.get("blobId"), "name": part.get("name") or "attachment",
        "contentType": part.get("type") or "application/octet-stream", "size": part.get("size", 0),
        "isInline": part.get("disposition") == "inline"}


def normalize_message(raw, request_header):
    """The public message shape of a JMAP Email object; the Message-ID is shown as the provider gave it.
    A missing id, partId or blobId is a KeyError, never a message with a gap."""
    def person(item):
        return {"emailAddress": {"address": item.get("email", ""), "name": item.get("name") or ""}}

    def people(key):
        return [person(item) for item in raw.get(key) or []]

    parts = raw.get("textBody") or raw.get("htmlBody") or []
    values = [raw.get("bodyValues", {}).get(part["partId"], {}) for part in parts]
    keywords = raw.get("keywords", {})
    attachments = [{**attachment_view(part), "id": part["blobId"]} for part in raw.get("attachments") or []]
    message_ids = raw.get("messageId")
    return {"id": raw["id"], "conversationId": raw["threadId"], "mailboxIds": raw["mailboxIds"],
        "subject": raw.get("subject") or "", "from": person((raw.get("from") or [{}])[0]),
        "toRecipients": people("to"), "ccRecipients": people("cc"), "bccRecipients": people("bcc"),
        "replyTo": people("replyTo"),
        "body": {"contentType": "Text" if raw.get("textBody") else "HTML",
            "content": "\n".join(value.get("value", "") for value in values)},
        "bodyTruncated": any(not value or value.get("isTruncated") or value.get("isEncodingProblem") for value in values),
        "keywords": keywords, "requestId": raw.get(request_header), "isDraft": bool(keywords.get("$draft")),
        "isRead": bool(keywords.get("$seen")), "hasAttachments": bool(attachments), "attachments": attachments,
        "internetMessageId": f"<{message_ids[0].strip('<>')}>" if message_ids else None,
        "references": raw.get("references") or [], "inReplyTo": raw.get("inReplyTo") or [],
        "receivedDateTime": raw.get("receivedAt"), "sentDateTime": raw.get("sentAt"), "webLink": None}
