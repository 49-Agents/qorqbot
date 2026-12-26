"""Gmail's source of contact times (``runtime.contact_times``): for each email address asked, the time of the newest mail that
address sent, or that a connected account sent to it (To, Cc or Bcc). Only that time leaves; nothing about an address is
logged.

An address costs one search in each connected account, which leaves out drafts, trash and spam, and at most ``CANDIDATES`` reads of a message without
its body."""

from __future__ import annotations

from datetime import datetime, timezone

MAX_RECIPIENTS = 20          # mail to more people than this is a mailing, not contact with any of them
CANDIDATES = 2               # the newest matches of the search: the second is read only when the first does not count


def newest_mail(client, addresses, since):
    """The ``read`` of the source: phone addresses and addresses without mail since ``since`` are left out. Not connected, a
    refusal or a rate limit ends the whole read with the client's ``DomainError``."""
    from qorqut.extension_contacts import ContactTime

    accounts = [client.at(item["account_id"]) for item in client.connections()]
    if not accounts:
        client.account_id()         # the client's own not-connected refusal
    after = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = []
    for address in addresses:
        if address.kind != "email":
            continue
        times = [at for at in (_newest(account, address.value, after) for account in accounts) if at is not None]
        if times:
            found.append(ContactTime(address, max(times)))
    return found


def _newest(client, email, after):
    for identity in client.search({"correspondent": email, "after": after, "limit": CANDIDATES})["ids"]:
        at = _time_with(email, client.envelope(identity))
        if at is not None:
            return at
    return None


def _time_with(email, message):
    """The found message's time when its own header lines name ``email`` and it is not a mailing, else None."""
    if message is None or not message["receivedDateTime"]:
        return None
    recipients = [*message["toRecipients"], *message["ccRecipients"], *message["bccRecipients"]]
    named = {item["emailAddress"]["address"].strip().lower() for item in (message["from"], *recipients)}
    if len(recipients) > MAX_RECIPIENTS or email not in named:
        return None
    received = datetime.fromisoformat(message["receivedDateTime"].replace("Z", "+00:00")).astimezone(timezone.utc)
    return min(received, datetime.now(timezone.utc))
