"""What became of a mail, and whether one like it is already sent or on its way; nothing here sends."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from qorqut import retired_operations
from qorqut.background.unconfirmed_send import sent_nothing
from qorqut.composition import public_ids
from qorqut.signoffs.recipients import LOOKED_UP, NOT_READ, UNREADABLE
from qorqut_operations.storage.repositories import decode_row

REPEAT_DAYS = 7
SENT_READ = 3  # newest mails per recipient read in the Sent folder
ENDED = ("succeeded", "failed", "cancelled")


def look_up(tool, *, draft=False) -> str:
    do, where = ("save it", "Drafts") if draft else ("send it", "Sent")
    return (f"Do not {do} again yet: search the {where} folder ({tool}_messages_search) and read {tool}_receipt_get again "
            "later.")


def sent_id(receipt):
    """Gmail names the sent mail; Fastmail moves the draft to Sent."""
    result = (receipt or {}).get("result") or {}
    return (result.get("submission") or {}).get("emailId") or result.get("draft_id")


def stored_receipt(job):
    stored = (job or {}).get("result_json") or {}
    return stored.get("external_receipt") or (stored.get("data") or {}).get("receipt") or {}


def mail_job(uow, program, job_id) -> dict:
    row = uow.connection.execute("SELECT * FROM jobs WHERE id=? AND kind=?", (job_id, program)).fetchone()
    return decode_row(row) if row else {}


def _dispatched(job):
    return bool((job.get("result_json") or {}).get("dispatch_intent"))


def mail_result(job, operation, receipt, *, tool) -> dict:
    receipt = receipt or stored_receipt(job)
    draft = "_draft_" in operation
    if receipt.get("state") == "completed":
        if draft:
            said, key = "draft saved", "draft_id"
            identity = ((receipt.get("result") or {}).get("draft") or {}).get("id")
        else:
            said, key, identity = "sent", "sent_id", sent_id(receipt)
        return {"mail": said, **({key: identity} if identity else {})}
    state, dispatched = job.get("state"), _dispatched(job)
    if receipt.get("state") == "failed" or state in ("failed", "cancelled") and (
            sent_nothing(job) or not dispatched and (job.get("error_json") or {}).get("code") != "external_unconfirmed"):
        return {"mail": "cancelled" if state == "cancelled" else "failed"}
    if state and state not in ENDED and not dispatched:
        return {"mail": "queued"}
    return {"mail": "not known", "look_up": look_up(tool, draft=draft)}


def _instant(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _subject(value):
    return " ".join(str(value or "").split()).casefold()


def _mail(args):
    """(everyone it goes to, subject)."""
    return ({str(address).lower() for key in ("to", "cc", "bcc") for address in args.get(key) or ()},
            _subject(args.get("subject")))


def _like(one, other):
    return one[1] == other[1] and bool(one[0] & other[0])


def repeat_facts(uow, client, account, args, *, program, operations, replaces=None) -> list:
    """At most one fact about the newest mail with these recipients and subject, waiting, unsent or recently sent.

    A reply counts only what came after the message it answers. ``replaces`` is the Signoff being superseded.
    """
    wanted = _mail(args)
    arrived = None
    if args.get("reply_message_id"):
        try:
            message = client.message(args["reply_message_id"])["message"]
            arrived = _instant(message.get("receivedDateTime") or message.get("sentDateTime"))
        except UNREADABLE:
            pass
    since = datetime.now(timezone.utc) - timedelta(days=REPEAT_DAYS)
    if arrived and arrived > since:
        since = arrived

    def answers(at):
        return not arrived or not _instant(at) or _instant(at) > arrived

    found, known = [], {args.get("reply_message_id")}
    waiting = uow.connection.execute(
        f"SELECT * FROM signoffs WHERE state='pending' AND superseded_by_id IS NULL "
        f"AND operation_name IN ({','.join('?' * len(operations))})", tuple(operations))
    for row in map(decode_row, waiting.fetchall()):
        shown = _mail({field["path"]: field.get("after") for change in (row["preview_json"] or {}).get("changes") or ()
                       for field in change.get("fields") or ()})
        if row["id"] != replaces and _like(wanted, shown) and answers(row["created_at"]):
            name = public_ids.names(uow, [("record", row["id"])]).get(row["id"], row["id"])
            found.append((f"waiting for approval, Signoff {name}", row["created_at"]))
    jobs = uow.connection.execute("SELECT * FROM jobs WHERE project_id IS NULL AND kind=?", (program,)).fetchall()
    for job in map(decode_row, jobs):
        stored, dispatched = job["arguments_json"], _dispatched(job)
        if (retired_operations.canonical(stored.get("operation")) not in operations
                or not _like(wanted, _mail(stored.get("arguments") or {}))):
            continue
        state = job["state"]
        at = job["updated_at"] if state == "succeeded" else job["created_at"]
        recent = _instant(job["updated_at"]) >= since
        if state not in ENDED and not dispatched:
            text = f"not sent yet, job {job['id']}"
        elif state == "succeeded" and recent:
            identity = sent_id(stored_receipt(job))
            text = f"sent, id in Sent {identity}" if identity else f"sent by job {job['id']}"
        elif dispatched and not sent_nothing(job) and (state not in ENDED or recent):
            text = f"maybe sent already (not confirmed), job {job['id']}"
        else:
            continue
        known.add(sent_id(stored_receipt(job)))
        if answers(at):
            found.append((text, at))
    more, unread = False, False
    try:
        sent, more = _in_sent(client, account, args, wanted, since, known)
        found += [(text, at) for text, at in sent if answers(at)]
    except UNREADABLE:
        unread = True
    if not found:
        return [("Same recipient and subject", f"Sent folder {NOT_READ.lower()}", None)] if unread else []
    text, at = max(found, key=lambda entry: _instant(entry[1]) or datetime.min.replace(tzinfo=timezone.utc))
    if len(found) > 1 or more:
        text += f"; {'at least ' if more else ''}{len(found) - 1} more (Sent folder, signoffs_list)"
    return [("Same recipient and subject", text, at)]


def _in_sent(client, account, args, wanted, since, known):
    """([(text, instant)], whether there are more than were read), also of mail no tool sent."""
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
            people = {str(item["emailAddress"].get("address") or "").lower()
                      for key in ("toRecipients", "ccRecipients") for item in message.get(key) or ()}
            # The provider's search also matches addresses and subjects that only contain these.
            if _like(wanted, (people, _subject(message.get("subject")))):
                known.add(identity)
                found.append((f"sent, id in Sent {identity}",
                              message.get("sentDateTime") or message.get("receivedDateTime")))
    return found, more
