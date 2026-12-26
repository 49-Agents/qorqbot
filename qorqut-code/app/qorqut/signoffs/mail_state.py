"""What became of a mail, and whether one like it is already sent or on its way. Both mail extensions use it.

It reads the stored jobs, the Signoffs still waiting and the mailbox's own Sent folder. It sends nothing, refuses nothing
and repeats nothing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from qorqut import retired_operations
from qorqut.background.unconfirmed_send import sent_nothing
from qorqut.composition import public_ids
from qorqut.signoffs.recipients import LOOKED_UP, NOT_READ, UNREADABLE
from qorqut_operations.storage.repositories import decode_row

REPEAT_DAYS = 7      # how long a sent mail is told to one with the same recipient and subject
SENT_READ = 3        # the newest mails of one recipient that are read in the Sent folder
ENDED = ("succeeded", "failed", "cancelled")


def look_up(tool, *, draft=False) -> str:
    """What to do before another try, for a mail whose fate is not known. ``tool`` is ``fastmail`` or ``google_gmail``."""
    do, where = ("save it", "Drafts") if draft else ("send it", "Sent")
    return (f"Do not {do} again yet: search the {where} folder ({tool}_messages_search) and read {tool}_receipt_get again "
            "later.")


def sent_id(receipt):
    """The id in Sent of the mail an engine receipt says was sent: Gmail names it, Fastmail moves the draft there."""
    result = (receipt or {}).get("result") or {}
    return (result.get("submission") or {}).get("emailId") or result.get("draft_id")


def stored_receipt(job):
    stored = (job or {}).get("result_json") or {}
    return stored.get("external_receipt") or (stored.get("data") or {}).get("receipt") or {}


def mail_job(uow, program, job_id) -> dict:
    """The stored job of one mail, for ``mail_result``; empty for any other id."""
    row = uow.connection.execute("SELECT * FROM jobs WHERE id=? AND kind=?", (job_id, program)).fetchone()
    return decode_row(row) if row else {}


def mail_result(job, operation, receipt, *, tool) -> dict:
    """In plain words what became of the draft or send of one mail job (``mail_job``). ``receipt`` is the engine's, or None
    when it has none or could not be asked."""
    receipt = receipt or stored_receipt(job)
    if receipt.get("state") == "completed":
        if "_draft_" in operation:
            identity = ((receipt.get("result") or {}).get("draft") or {}).get("id")
            return {"mail": "draft saved", **({"draft_id": identity} if identity else {})}
        identity = sent_id(receipt)
        return {"mail": "sent", **({"sent_id": identity} if identity else {})}
    state = job.get("state")
    dispatched = bool((job.get("result_json") or {}).get("dispatch_intent"))
    if receipt.get("state") == "failed" or state in ("failed", "cancelled") and (
            sent_nothing(job) or not dispatched and (job.get("error_json") or {}).get("code") != "external_unconfirmed"):
        return {"mail": "cancelled" if state == "cancelled" else "failed"}
    if state and state not in ENDED and not dispatched:
        return {"mail": "queued"}
    return {"mail": "not known", "look_up": look_up(tool, draft="_draft_" in operation)}


def repeat_facts(uow, client, account, args, *, program, operations, replaces=None) -> list:
    """At most one fact ``(label, text, instant)``: the newest mail with the recipient and subject of ``args`` that waits for
    approval, is not sent yet, may have been sent or was sent within ``REPEAT_DAYS``, and how many more there are. A reply
    counts only what was written after the message it answers arrived, so the earlier turns of its thread are not told.

    ``operations`` are the send tools of ``program``; ``account`` is the engine's view of the sending account; ``replaces``
    is the Signoff this proposal takes the place of."""
    wanted = _mail(args)
    arrived = _arrived(client, args.get("reply_message_id"))
    since = max(filter(None, (datetime.now(timezone.utc) - timedelta(days=REPEAT_DAYS), arrived)))
    answers = lambda at: not arrived or not _instant(at) or _instant(at) > arrived
    found, known = [], {args.get("reply_message_id")}
    waiting = uow.connection.execute(
        f"SELECT * FROM signoffs WHERE state='pending' AND superseded_by_id IS NULL "
        f"AND operation_name IN ({','.join('?' * len(operations))})", tuple(operations))
    for row in map(decode_row, waiting.fetchall()):
        if row["id"] != replaces and _like(wanted, _shown(row["preview_json"])) and answers(row["created_at"]):
            name = public_ids.names(uow, [("record", row["id"])]).get(row["id"], row["id"])
            found.append((f"waiting for approval, Signoff {name}", row["created_at"]))
    for job in map(decode_row, uow.connection.execute("SELECT * FROM jobs WHERE project_id IS NULL AND kind=?",
                                                      (program,)).fetchall()):
        stored, dispatched = job["arguments_json"], bool((job["result_json"] or {}).get("dispatch_intent"))
        if (retired_operations.canonical(stored.get("operation")) not in operations
                or not _like(wanted, _mail(stored.get("arguments") or {}))):
            continue
        at = job["updated_at"] if job["state"] == "succeeded" else job["created_at"]
        recent = _instant(job["updated_at"]) >= since
        if job["state"] not in ENDED and not dispatched:
            text = f"not sent yet, job {job['id']}"
        elif job["state"] == "succeeded" and recent:
            identity = sent_id(stored_receipt(job))
            text = f"sent, id in Sent {identity}" if identity else f"sent by job {job['id']}"
        elif dispatched and not sent_nothing(job) and (job["state"] not in ENDED or recent):
            text = f"maybe sent already (not confirmed), job {job['id']}"
        else:
            continue
        known.add(sent_id(stored_receipt(job)))
        if answers(at):
            found.append((text, at))
    more_in_sent, unread = False, False
    try:
        sent, more_in_sent = _in_sent(client, account, args, wanted, since, known)
        found += [(text, at) for text, at in sent if answers(at)]
    except UNREADABLE:
        unread = True
    if not found:
        return [("Same recipient and subject", f"Sent folder {NOT_READ.lower()}", None)] if unread else []
    text, at = max(found, key=lambda entry: _instant(entry[1]) or datetime.min.replace(tzinfo=timezone.utc))
    if len(found) > 1 or more_in_sent:
        text += (f"; {'at least ' if more_in_sent else ''}{len(found) - 1} more (Sent folder, signoffs_list)")
    return [("Same recipient and subject", text, at)]


def _arrived(client, identity):
    """When the message a reply answers arrived, or None: then the reply is compared as a new mail is."""
    if not identity:
        return None
    try:
        message = client.message(identity)["message"]
        return _instant(message.get("receivedDateTime") or message.get("sentDateTime"))
    except UNREADABLE:
        return None


def _in_sent(client, account, args, wanted, since, known) -> tuple:
    """``([(text, instant)], whether there are more than were read)`` from the mailbox's own Sent folder, also mail no tool
    sent, for the first ``LOOKED_UP`` recipients."""
    sent = {folder.get("role"): folder["id"] for folder in account["folders"]}["sent"]
    found, more = [], False
    for address in sorted(wanted[0])[:LOOKED_UP]:
        ids = client.search({"to": address, "in_mailbox": sent, "subject": args["subject"],
                             "after": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": SENT_READ + 1})["ids"]
        more = more or len(ids) > SENT_READ
        for identity in ids[:SENT_READ]:
            if identity in known:
                continue
            message = client.message(identity)["message"]
            people = {str(item["emailAddress"].get("address") or "").lower() for key in ("toRecipients", "ccRecipients")
                      for item in message.get(key) or ()}
            # The provider's search also finds addresses and subjects that only contain these.
            if _like(wanted, (people, _subject(message.get("subject")))):
                known.add(identity)
                found.append((f"sent, id in Sent {identity}",
                              message.get("sentDateTime") or message.get("receivedDateTime")))
    return found, more


def _instant(value):
    """A stored or provider time as an aware instant, or None."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _subject(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _mail(args) -> tuple:
    """What two mails are compared by: everyone one goes to, and its subject."""
    return ({str(address).lower() for key in ("to", "cc", "bcc") for address in args.get(key) or ()},
            _subject(args.get("subject")))


def _like(one, other) -> bool:
    return one[1] == other[1] and bool(one[0] & other[0])


def _shown(preview) -> tuple:
    """``_mail`` of a waiting mail card, as the owner would approve it now."""
    fields = {field["path"]: field.get("after") for change in (preview or {}).get("changes") or ()
              for field in change.get("fields") or ()}
    return _mail(fields)
