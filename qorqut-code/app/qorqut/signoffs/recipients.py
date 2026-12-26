"""Facts a message card shows about its recipients and earlier mail; a failed read is said, never raised.

A fact is (label, text) or (label, text, instant), the arguments of ``PlanBuilder.fact``.
"""
from __future__ import annotations

from qorqut_operations.contracts import DomainError

NOT_READ = "Could not be read when this was proposed"
EXCERPT = 200
LOOKED_UP = 3  # recipients whose earlier mail is read
UNREADABLE = (DomainError, AttributeError, KeyError, TypeError)


def excerpt(text) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= EXCERPT else text[:EXCERPT - 1].rstrip() + "…"


def _address(item):
    return str(item["emailAddress"].get("address") or "").lower()


def _people(message, *fields):
    return [item for field in fields for item in message.get(field) or ()]


def _person(name, address):
    return f"{name} · {address}" if name else str(address)


def _words(message):
    own = " ".join(line for line in str(message["body"]["content"]).splitlines() if not line.lstrip().startswith(">"))
    return f"“{message.get('subject') or 'No subject'}” {excerpt(own)}".rstrip()


def _at(message):
    return message.get("receivedDateTime") or message.get("sentDateTime")


def mail_facts(client, args, account, readable) -> list:
    """``readable(client.message(id))`` turns an HTML body into words."""
    facts, known = [], {str(item.get("email", "")).lower() for item in account.get("identities") or []}
    if args.get("reply_message_id"):
        try:
            answered = readable(client.message(args["reply_message_id"]))["message"]
            sender = answered["from"]
            known |= {_address(item)
                      for item in (sender, *_people(answered, "toRecipients", "ccRecipients", "replyTo"))}
            email = sender["emailAddress"]
            who = _person(email.get("name"), email.get("address"))
            facts.append(("Answers", f"{who}: {_words(answered)}", _at(answered)))
        except UNREADABLE:
            facts.append(("Answers", NOT_READ))
    people = list(dict.fromkeys(address.lower() for key in ("to", "cc", "bcc") for address in args.get(key) or ()))
    people = [address for address in people if address not in known]
    for address in people[:LOOKED_UP]:
        try:
            facts += _earlier(client, address, account, readable)
        except UNREADABLE:
            facts += [("Recipient", address), ("Earlier mail", NOT_READ)]
    if people[LOOKED_UP:]:
        facts.append(("Further recipients", f"{len(people) - LOOKED_UP} more, whose earlier mail was not looked up"))
    return facts


def _earlier(client, address, account, readable):
    sent = {folder.get("role"): folder["id"] for folder in account["folders"]}["sent"]
    name, mail = "", []
    for label, query, people in (
            ("They wrote", {"from": address}, lambda message: [message["from"]]),
            ("You wrote", {"to": address, "in_mailbox": sent},
             lambda message: _people(message, "toRecipients", "ccRecipients"))):
        for identity in client.search({**query, "limit": LOOKED_UP})["ids"]:
            message = readable(client.message(identity))["message"]
            # The provider's search also matches addresses that only contain this one.
            if person := next((item for item in people(message) if _address(item) == address), None):
                name = name or person["emailAddress"].get("name") or ""
                mail.append((label, _words(message), _at(message)))
                break
    mail.sort(key=lambda fact: fact[2] or "")
    return [("Recipient", _person(name, address)), *(mail or [("Earlier mail", "None with this address")])]
