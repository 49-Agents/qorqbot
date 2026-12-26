from .fastmail import ProviderError
from .models import digest_of


def recipients(data, name):
    return sorted(item["emailAddress"]["address"].lower() for item in data.get(name, []))


def verify_approved_message(provider, mailbox, message, observed, *, is_draft=True, check_approval=None):
    """Raises ProviderError unless the saved message equals the approval; check_approval runs before each provider read."""
    check = check_approval or (lambda: None)
    if message.forward_message_id:
        check()
        message = provider.composed_project_message(mailbox, message)

    def text(value):
        return value.replace("\r\n", "\n").rstrip("\n")

    sender = observed.get("from", {}).get("emailAddress", {})
    if (observed.get("isDraft") is not is_draft or observed.get("bodyTruncated")
            or observed.get("requestId") != message.request_id or observed.get("subject") != message.subject
            or sender.get("address", "").lower() != message.from_address
            or message.from_name and sender.get("name", "") != message.from_name
            or text(observed.get("body", {}).get("content", "")) != text(message.body)
            or any(recipients(observed, name) != sorted(approved) for name, approved in (
                ("toRecipients", message.to), ("ccRecipients", message.cc), ("bccRecipients", message.bcc),
                ("replyTo", [message.reply_to] if message.reply_to else [])))):
        raise ProviderError("provider_draft_changed")
    replies = observed.get("inReplyTo") or []
    parent = None
    if message.reply_message_id:
        check()
        parent = (provider.get_message(mailbox, message.reply_message_id).get("internetMessageId") or "").strip("<>")
    if replies != ([parent] if message.reply_message_id else []) or parent == "":
        raise ProviderError("provider_reply_changed")
    check()
    found = []
    for item in provider.attachments(mailbox, observed["id"]):
        check()
        content = provider.attachment(mailbox, observed["id"], item["id"])
        found.append((item["name"], item["contentType"].lower(), digest_of(content)))
    if sorted(found) != sorted((item.filename, item.content_type, item.sha256) for item in message.attachments):
        raise ProviderError("provider_attachments_changed")
