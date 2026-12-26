---
name: qorqut-plugin-fastmail
description: How to read, organize and send the owner's Fastmail mail with the Fastmail tools, and never send an email the owner has not approved.
read_for: "Reading, organizing and sending the owner's Fastmail mail: `fastmail_*`"
---

# Fastmail

Provider guide for Email Management. It supplements `instructions.md`, `providers/README.md` and the account's `inboxes/` file;
it never replaces the owner's recorded sender choice or approval setting, and it grants no access.

## How Fastmail is reached

Fastmail is reached with the Fastmail tools (`fastmail_*`) or the managed browser, as the owner chose in the account's `inboxes/`
file. The tools exist while Fastmail is connected (the owner's API token is set up; see `extensions_setup`), your grants allow
Global Fastmail operations, and the tools are visible in this session. Do not promise them otherwise. If a call is refused for
authority, report that to the owner; do not work around it. If the tools are not available, use the managed browser only when
the owner's saved route in `inboxes/` allows that fallback; otherwise report it and ask.

One Fastmail account can host many aliases, and an alias is an identity of that account. Which alias suits which Project is the
owner's recorded guidance in `inboxes/`: use it, and never invent an association. No Project, folder or company implies a sender.
Every `fastmail_*` call names the account (`account_id`, as reported by `fastmail_capabilities_get`).

Login and verification follow browser-control's website sign-in: Ordubashy signs in and asks the owner for a password or code it
does not have; other agents ask Ordubashy (a session with `session_report`, kind `question`). Consent is the owner's. Never record a password or code.

## Reading and organizing

- Reads: `fastmail_capabilities_get`, `fastmail_identities_list`, `fastmail_folders_list`, `fastmail_messages_search`,
  `fastmail_message_get`, `fastmail_thread_get` and `fastmail_attachment_get` (follow `next_offset` until it equals `total`).
  Results come in pages; ask for the next page rather than assuming the first is everything.
- Updates and deletes carry the `expected_state` read from the engine and fail if the object has changed since. Read the object
  again before trying again; do not guess a state.
- Organizing changes (message updates and deletes, folders, drafts, vacation reply, masked email) queue one background job each
  and return its `job_id`; the outcome is read with `fastmail_receipt_get`. Saving a draft sends nothing.
- Do not delete or rename addresses, folders or messages, or move existing mail, unless that is part of the request.

## Linking original email to a Task or Story

For email-based work, read the original with `fastmail_message_get` and put its `message.note_ref` into a Task progress
note's `note_refs`, as it is: it already carries the account the read verified and needs no `fastmail_capabilities_get`.
It names that one message by `message.id` (the provider message ID, not `internetMessageId`). `conversationId` identifies the
chain for `fastmail_thread_get`, not the cited message; a thread page lists message IDs, so open the message you cite.
Where only the IDs are at hand, the form is `fastmail:<account_id>:<message.id>`, each ID percent-escaped like JavaScript
`encodeURIComponent`.

In a newsletter or other list mail the long web addresses are cut: `[cut link 1: https example.com/path]`, counted in
`body.links_cut`. Read the message again with `body_format=text` before you open, quote, record or pass on one of them.

The owner can open that reference as the original incoming and outgoing chain while Fastmail is connected. A reference grants no
mailbox access and may become unavailable if the account, permissions or connection change. Keep the overview factual and
concise; do not copy an entire email chain into a note or invent a link from an internet Message-ID.

## Sending with the Fastmail tools

- Name the account and the sender identity explicitly: `identity_id` and the matching `from_address`, which must be the
  identity's own address. Use a real provider identity for From. If the address and identity do not match, or the identity has an
  automatic Bcc or Reply-To, the call is rejected before anything is queued; ask the owner instead of picking another sender.
- Call `fastmail_send`, `fastmail_reply` or `fastmail_forward` with the exact sender, recipients, subject, body and attachments.
  The result is `signoff_required` with the pending Signoff; nothing is queued or sent yet. The owner reviews a frozen preview
  (From, To, Cc, Bcc, subject, body and attachment details; a forward also shows the original message).
- The owner can edit only the subject and body on the Signoff. Save creates a revised proposal and does not approve it. Approve
  queues exactly that proposal for sending. A rejected or superseded proposal cannot send. Recipients, sender and attachments
  stay frozen; changing one needs a new proposal. A forward whose source was truncated cannot be proposed.
- Fastmail sending always requires this Signoff; a prose waiver, an `allow` override or an earlier "send without asking" cannot
  bypass it. Never substitute a generic `signoffs_input_create` question, and never send again after approval. For the managed
  browser, follow `instructions.md`.
- Attach files by `source` and `expected_sha256`, as `whatsapp_send_file` does.
  Limits: at most 50 recipients per field, 10 files of 20 MiB together, and a body of at most 50,000 characters.
  If the answer names a like mail, check it before going on.

## Delivery and receipts

When an earlier send is in question, start with the **same sending account**, its Signoff and queued job/request ID.
If the earlier record supplied a provider message ID, read that exact message in the same account, regardless of which folder
contains it; compare the sender, recipients, subject and available attachment details with the approved message. Retain the
record reference and the receipt's actual state. A generic Sent-folder search that finds nothing, a stale draft, or an unrelated
rejected Signoff does not negate an earlier receipt or prove that nothing was sent. If the original cannot be verified, report
it as unconfirmed; do not silently resend or create a fresh send attempt. Ask the owner how to proceed if uncertainty remains.
A provider submission or sender-side copy does not by itself prove recipient delivery, and similar messages with different
attachment metadata are not proof of identical files.

- The Signoff shows the send's progress: queued, sending, reconciling, submitted, failed or unconfirmed. Submitted means Fastmail
  accepted the message for sending: tell the owner it was sent. It does not show that the recipient received it, so never say it
  was delivered or received. If the receipt's submission carries a deliveryStatus, report exactly what it says for each recipient.
  Flag only a send that is failed, unconfirmed or still reconciling.
- Read the outcome on the Signoff, or with `fastmail_receipt_get` and the request id (the queued job id). It returns the engine's
  receipt, if any, and the job's own state, attempts and `error_code`; `not_found` means neither exists yet.
- The engine records its intent before a single dispatch, and a timeout, restart or lost response never dispatches the action
  again. A `prepared` or `uncertain` receipt keeps the job pending, and the receipt is read again every 15 seconds. After eight
  attempts the job ends as `external_unconfirmed`: it is never guessed as sent or failed. Inspect the same request's receipt and any exact sender-side
  record in that account, and tell the owner what you observed. `provider_unavailable` with "nothing was sent" means Fastmail was not connected
  before anything was dispatched.
- After a timeout or unclear result, look up the original request's receipt or exact sender-side record in the same account. Never resend with a new request. Report only what the original receipt or exact sender-side record establishes; neither alone proves recipient delivery. A legacy send job without exact owner approval must not be retried as a new send;
  review its receipt first.
