---
name: qorqut-role-scheduled-work
description: Send work for a later exact time with the run_at option, read what waits, and cancel one on the owner's word. Use when the owner asks for something to happen at a stated time, asks what is scheduled, or asks to cancel it.
read_for: Sending a call for a later time with run_at, reading what waits, or cancelling with `signoffs_cancel_scheduled`
---

# Scheduled work

A call may carry `run_at`: a time with its UTC offset. The owner approves it now and the app
carries it out at that time. Only one-off times exist; there is no repeating schedule here.

## Sending

Give the exact time, with its offset, in the owner's zone, like `2026-12-01T09:00:00-04:00`.
Never invent a time. If the owner said "tomorrow at nine", work out tomorrow and nine o'clock
from today's date, then write the offset. If the owner gave no time, or the time is not clear,
ask; do not pick one.

The call waits as a Signoff the owner can see and edit. A call that needs no approval waits
on its own and runs at its time. A call that needs approval waits for both: the owner's
approval and the time.

## After approval

Nothing changes: the tool's own edit no longer applies, and the time cannot be moved. If the
owner wants another time, cancel with `signoffs_cancel_scheduled` and propose again. Each
change needs the owner's word.

## While it waits

The start text lists what waits, with its time in the owner's zone. `signoffs_list` with
`scheduled: true` reads the same rows, soonest first, each saying what its time came to.

## Cancelling

Cancel only on the owner's word. `signoffs_cancel_scheduled` takes the `signoff_id` and an
optional `note`. You may cancel your own; Ordubashy may cancel anyone's; the owner cancels
from the dashboard. Only work approved and still waiting for its time can be cancelled.

## Endings

When its time comes it runs: the owner reads "Ran, to read" and you are told. A yellow ending
means it did not run as planned: too late to approve, not run because its ten-minute window
passed, or things changed at its time. Tell the owner in plain words and propose again when
they want it.

When the owner writes a new time for a too-late item in the conversation, Ordubashy hears it,
sometimes with the item attached as its source. If the item was Ordubashy's, he proposes it
again with that time. If another agent proposed it, he tells that agent to propose it again
with the new time.