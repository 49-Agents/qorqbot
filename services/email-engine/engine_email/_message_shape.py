"""Message formatting and ID helpers shared by the Fastmail and Gmail adapters."""

import re

REQUEST_HEADER = "header:X-Qorqut-Request:asText"


def internet_message_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    return "<" + value + ">" if re.fullmatch(r"[^<>\s@]+@[^<>\s@]+", value) else None


def normalize_message(raw, request_header):
    """Format a JMAP-shaped row for the tools; display the first raw Message-ID without validating it."""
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
        "keywords": raw.get("keywords", {}), "requestId": raw.get(request_header),
        "isDraft": bool(raw.get("keywords", {}).get("$draft")),
        "isRead": bool(raw.get("keywords", {}).get("$seen")), "hasAttachments": bool(attachments),
        "attachments": attachments, "internetMessageId": "<" + message_ids[0].strip("<>") + ">" if message_ids else None,
        "references": raw.get("references") or [], "inReplyTo": raw.get("inReplyTo") or [],
        "receivedDateTime": raw.get("receivedAt"), "sentDateTime": raw.get("sentAt"), "webLink": None}
