---
name: qorqut-role-calendar
description: Use the owner's native Qorqut Calendar - list calendars, read, create, change or delete events, respond to invitations - and send a Google change that notifies guests through calendar_event_invite, which waits for the owner's Signoff.
read_for: The owner's calendar, reading or changing events (`calendar_*`)
---

# Calendar

Use the native `calendar_*` tools in Global: `calendar_calendars_list`, `calendar_events_list`,
`calendar_event_get`, `calendar_event_create`, `calendar_event_update`, `calendar_event_delete`
and `calendar_event_respond`, and `calendar_event_invite` for a Google change that invites people. Changes go straight to the
provider, except that one. This skill grants no tool.

## Everyday use

- Personal events (errands, appointments, time blocks; no invitation) go on the calendar and account
  the owner selected; use another only if the owner asks. Ask which one only when none is selected,
  then reuse the answer. Use only connections `calendar_calendars_list` returns. If none is
  connected, say so; for Google, Ordubashy sets the connection up with `google_setup`; other providers
  follow that connector's own instructions, and you invent no connection.
- Promise only what the connection and the tools report: do not assume secondary or shared
  calendars, video links or other provider features.
- Read the current event and its revision before an edit; a `series_id` covers the whole series.
  Reuse the idempotency key after a lost response, and read the event again after an uncertain
  result before another attempt.
- Reminders belong on the event. Invent no scheduling hours, buffers or conflict rules.
- A private change (no guests, nobody notified) may run when the owner asks for it.
- Whether guests are told depends on the calendar connection. When the result's invitations.sent is true, the provider delivered the invitation or update: do not send a second one by email. When it is false, the guest is only on the event: propose a message or email to them. RSVPs are sent by the provider;
  which sender or inbox email uses is Email Management's concern.

## Changes that notify other people

For a Google calendar, a change that invites or notifies other people (creating an event with guests, adding or removing
guests, changing or cancelling an event that has guests) goes through `calendar_event_invite`. It waits for the owner's
Signoff and makes the call only after approval; the direct tools refuse such a change and name it.
`calendar_event_respond` needs no approval, and reading an invitation accepts nothing.

For any other provider nothing holds the change, so get the owner's Signoff first:

1. Create an owner-input request with `signoffs_input_create` (see owner-input) with
   `form.response_policy: owner_only`, `form.selection_mode: single` and choices `approve` and
   `decline`. The explanation names the connection and calendar, event title, exact time and timezone, the guests, what they will receive (invitation, update or cancellation) and the
   event revision.
2. Read the saved response with `signoffs_get`. Act only when it selected `approve` and its notes ask
   for no change. The request executes nothing; you make the call afterward, exactly as approved.
3. Changed details or a new revision need a new request. A declined or unanswered one is not acted on.

This is an instruction to you. The calendar tools do not enforce it, so do not call them first. Only an
explicit owner instruction waives it, recorded in Email Management's local `instructions.md`; never
infer one.
