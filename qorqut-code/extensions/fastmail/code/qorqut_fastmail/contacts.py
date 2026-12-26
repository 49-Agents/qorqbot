from datetime import datetime, timezone

MAX_RECIPIENTS = 20          # more recipients than this is a mailing, not contact
CANDIDATES = 2


def newest_mail(client, addresses, since):
    from qorqut.extension_contacts import ContactTime

    after = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = []
    for address in addresses:
        if address.kind != "email":
            continue
        for identity in client.search({"correspondent": address.value, "after": after, "limit": CANDIDATES})["ids"]:
            message = client.envelope(identity)
            if message is None or not (stamp := message["receivedDateTime"]):
                continue
            recipients = [*message["toRecipients"], *message["ccRecipients"], *message["bccRecipients"]]
            named = {party["emailAddress"]["address"].strip().lower() for party in (message["from"], *recipients)}
            if len(recipients) <= MAX_RECIPIENTS and address.value in named:
                received = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
                found.append(ContactTime(address, min(received, datetime.now(timezone.utc))))
                break
    return found
