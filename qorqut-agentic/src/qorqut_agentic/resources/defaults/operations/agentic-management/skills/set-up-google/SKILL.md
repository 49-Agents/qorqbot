---
name: set-up-google
description: Connect the owner's own Google account so Ordubashy can read and send their Gmail (every send waits for their Signoff) and later use Calendar; check it, fix it or disconnect it.
read_for: Connecting, checking, fixing or disconnecting the owner's Google (Gmail, Calendar)
---

# Set up Google

With Google connected you read and search the owner's Gmail, send as the owner
(every send waits for their Signoff), and are told about new mail as inbox
notes. The owner's own Google app makes the connection; you make it in the
agent browser. The tool results carry the exact steps; this page only says
where to start.

## Check first

Call `google_setup` with action `status`.

- `connected`: it is already on. Tell the owner the address in one line.
- `not_set_up`: ask the owner (below).
- `approved` or `waiting_for_google`: set-up is open. Follow the `next` text
  `status` returns.
- `needs_attention`: Google no longer accepts the saved access. Set that
  account up again; the new access replaces the old one.

`accounts` names the connected accounts when there are several. Another account
is added by the same steps, in a Google app of its own; the others go on.

## Connecting

1. Call `google_setup_start`. The owner approves once on one card. Nothing is
   made in Google before that.
2. Follow the steps in its result. The owner only signs in to Google in the
   live browser view when Google asks; never type or ask for a password. Do
   everything else yourself.
3. Call `google_setup` with action `connect`, the client id and the client
   secret. Open the Google address it returns in the agent browser and approve
   every permission yourself; the owner approved this on the card. Qorqbot
   finishes by itself.

Work Google's pages out yourself; do not ask the owner where to click. Never
write the client secret in Chat, a note, a Task or anywhere except that one
call.

If the owner cannot make a Google app or an organisation blocks it, tell them
in one line and record it as open. Do not look for a workaround.

## Confirm

Call `google_setup` with action `status`. Report connected only when it says
`connected`, in one line with the address. If it does not, say so and what it
names.

## Using it

The `google_gmail_*` tools read, search and draft. `google_gmail_send`,
`google_gmail_reply` and `google_gmail_forward` always wait for the owner's
Signoff; never say a message was sent until the outcome says so.

## Disconnecting

Call `google_setup` with action `disconnect` when the owner asks, with `email`
when several accounts are connected.
