"""What the card of a message shows beside the message: who gets it and what came before.

The program reads these facts itself while the card is prepared, so the agent that proposes the message cannot leave them
out. None of them is part of what is sent. A read that fails is said on the card and never stops the proposal.

A fact is ``(label, text)`` or ``(label, text, instant)``, the arguments of ``PlanBuilder.fact``. ``mail_facts`` serves both
mail extensions, whose clients answer in the mail engine's one message shape."""

from __future__ import annotations

from qorqut_operations.contracts import DomainError

NOT_READ = "Could not be read when this was proposed"
EXCERPT = 200
LOOKED_UP = 3      # people of one mail whose earlier mail is read: each costs a few engine calls
UNREADABLE = (DomainError, AttributeError, KeyError, TypeError)


def excerpt(text) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= EXCERPT else text[:EXCERPT - 1].rstrip() + "…"


def mail_facts(client, args, account, readable) -> list:
    """The message a reply answers, then everyone else the mail goes to with the newest mail in each direction.

    ``account`` is the engine's view of the sending account (its identities and folders); ``readable`` turns an HTML body
    into words."""
    facts, known = [], {str(item.get("email", "")).lower() for item in account.get("identities") or []}
    if args.get("reply_message_id"):
        try:
            answered = _message(client, args["reply_message_id"], readable)
            known |= {_address(item) for item in (answered["from"], *_people(answered, "toRecipients", "ccRecipients", "replyTo"))}
            facts.append(("Answers", f"{_person(answered['from'])}: {_words(answered)}", _at(answered)))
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


def _earlier(client, address, account, readable) -> list:
    """One recipient: the name their mail gives, and the newest mail from and to them."""
    sent = {folder.get("role"): folder["id"] for folder in account["folders"]}["sent"]
    name, mail = "", []
    for label, query, people in (("They wrote", {"from": address}, lambda message: [message["from"]]),
                                 ("You wrote", {"to": address, "in_mailbox": sent},
                                  lambda message: _people(message, "toRecipients", "ccRecipients"))):
        for identity in client.search({**query, "limit": LOOKED_UP})["ids"]:
            message = _message(client, identity, readable)
            # The provider's search also finds addresses that only contain this one.
            person = next((item for item in people(message) if _address(item) == address), None)
            if person is not None:
                name = name or person["emailAddress"].get("name") or ""
                mail.append((label, _words(message), _at(message)))
                break
    who = ("Recipient", f"{name} · {address}" if name else address)
    return [who, *(sorted(mail, key=lambda fact: fact[2] or "") or [("Earlier mail", "None with this address")])]


def _message(client, identity, readable) -> dict:
    return readable(client.message(identity))["message"]


def _people(message, *fields) -> list:
    return [item for field in fields for item in message.get(field) or ()]


def _address(item) -> str:
    return str(item["emailAddress"].get("address") or "").lower()


def _person(item) -> str:
    name, address = item["emailAddress"].get("name"), item["emailAddress"].get("address")
    return f"{name} · {address}" if name else str(address)


def _words(message) -> str:
    """The subject and the start of what this message itself says, without the lines it quotes."""
    own = " ".join(line for line in str(message["body"]["content"]).splitlines() if not line.lstrip().startswith(">"))
    return f"“{message.get('subject') or 'No subject'}” {excerpt(own)}".rstrip()


def _at(message):
    return message.get("receivedDateTime") or message.get("sentDateTime")
