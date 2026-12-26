from datetime import datetime, timezone

MAX_RECIPIENTS = 20  # more is a mailing, not contact
CANDIDATES = 2  # the second match is read only when the first does not count


def newest_mail(client, addresses, since):
    from qorqut.extension_contacts import ContactTime

    accounts = [client.at(item["account_id"]) for item in client.connections()]
    if not accounts:
        client.account_id()  # raises the not-connected refusal
    after = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = []
    for address in addresses:
        if address.kind != "email":
            continue
        times = [at for account in accounts if (at := _newest(account, address.value, after)) is not None]
        if times:
            found.append(ContactTime(address, max(times)))
    return found


def _newest(client, email, after):
    for identity in client.search({"correspondent": email, "after": after, "limit": CANDIDATES})["ids"]:
        message = client.envelope(identity)
        if message is None or not message["receivedDateTime"]:
            continue
        recipients = [*message["toRecipients"], *message["ccRecipients"], *message["bccRecipients"]]
        named = {item["emailAddress"]["address"].strip().lower() for item in (message["from"], *recipients)}
        if len(recipients) <= MAX_RECIPIENTS and email in named:
            received = datetime.fromisoformat(message["receivedDateTime"].replace("Z", "+00:00"))
            return min(received.astimezone(timezone.utc), datetime.now(timezone.utc))
    return None
