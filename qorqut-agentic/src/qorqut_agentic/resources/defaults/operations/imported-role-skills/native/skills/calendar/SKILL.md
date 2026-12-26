---
name: qorqut-role-calendar
description: Keep the owner's calendar right with the native Qorqut Calendar tools - every commitment on it once, at the right time and zone, with how to join - and send any change that invites or notifies other people, on every calendar connection, through calendar_event_invite, which waits for the owner's Signoff.
read_for: The owner's calendar, reading or changing events (`calendar_*`)
---

# Calendar

The calendar is where the owner looks to know where to be and when. It is right when every commitment with a
date and time is on it once, at the right time, with what the owner needs to show up. Keeping it right is your
job; the owner should not have to ask for it event by event.

Use the native `calendar_*` tools in Global: `calendar_calendars_list`, `calendar_events_list`,
`calendar_event_get`, `calendar_event_create`, `calendar_event_update`, `calendar_event_delete`
and `calendar_event_respond`, and `calendar_event_invite` for any change that invites or notifies other
people. Changes go straight to the provider, except that one. Change the calendar only with these tools, not
through a calendar website in the browser. Use only connections `calendar_calendars_list` returns. If none
is connected, say so; for Google, Ordubashy sets the connection up with `google_setup`; other providers
follow that connector's own instructions, and you invent no connection. This skill grants no tool.

## Every commitment has an event

- When the owner tells you about something with a date and time (a meeting, call, appointment, booking, trip),
  or one is agreed in a conversation, mail or booking you handle for them, put it on the calendar in that turn.
  Do not wait to be asked. An event with no guests notifies nobody and needs no approval.
- If you do not have the start time, ask for it and add the event when you have it; never guess a start. A
  guessed end is fine when the description says it is a placeholder.
- When the time, place or way to join changes, or the thing is cancelled, change or delete the event in that
  turn.
- What you learn about an event goes in its description (who confirmed it, that the end is a placeholder, that
  the owner does not need to be there), so it is known the next time the calendar is read. Reminders belong on
  the event.
- Tell the owner in one line what you added, moved or removed.

## Once, on one calendar

- Before you create, list that day on every calendar and look for the same commitment: the same people or
  subject at the same time, whatever its title. It may already be there as an invitation someone else sent or as
  a booking another agent made.
- If it is there, add nothing: update it, or leave the invitation as it is. If someone's invitation arrives for
  an event you created yourself, keep the invitation and delete yours.
- An event lives on one calendar. Never copy it to a second one. If the owner cannot see an event, ask which
  calendar they look at and move it there.
- Put an event on the calendar the owner has named for that kind of event. When they have not said, use the one
  that already holds events of that kind; ask only if that does not settle it.

## Time and zone

- Every timed event gets a named zone. On create, and on any update that changes a time, pass `timezone` as an
  IANA name (for example America/New_York) with `start` and `end`. An offset alone (`-04:00`) is not enough: the
  provider may then keep the clock time in the calendar's own zone, hours from what you meant.
- Use the owner's zone: the installation time zone, which `actions_config_get` returns, unless the owner has
  said they will be elsewhere that day.
- When someone gives a time in another zone, convert it to the owner's zone and put the other zone's time in the
  description.

## Check what was saved

- The reply to a write can simply repeat what you sent. After every create and every change of time, read the
  event with `calendar_event_get` and compare the start, end and zone with what you meant. Correct any
  difference before you tell anyone the event is set.
- Read the current event and its revision before an edit; a `series_id` covers the whole series. Reuse the
  idempotency key after a lost response, and read the event again after an uncertain result before another
  attempt.

## A call says how to join

- An event for a call carries how to join, in `location` and in the description, before any invitation goes
  out: the link, or who calls whom and on what (phone, a messaging app), or the address when it is in person.
- On a Google connection `google_meet: true` makes the link. Other providers cannot make one: create it in the
  video service the owner uses, in the browser, signed in to the account the invitation comes from, and put it
  on the event. If you cannot, tell the owner then, not at the time of the call.
- Promise only what the connection and the tools report: do not assume secondary or shared calendars, video
  links or other provider features.

## Up to date

When the owner asks whether the calendar is up to date, or asks you to reconcile it, do all of this before you
answer:

1. List every calendar for the days in question; when none are named, today and the days ahead that have plans.
2. Collect what should be on those days: commitments in open Tasks and their threads, what the owner told you,
   bookings agents reported, and invitations and confirmations in the mail and messages you can read.
3. Compare, and fix: add what is missing; remove a double, keeping the invitation or the event with guests;
   correct a wrong time, zone or place; add the way to join to a call that lacks it; take off what was
   cancelled.
4. Put what you cannot settle yourself (a time you do not have, an invitation not answered) to the owner as
   questions.
5. List the days again and give the owner what the calendar now shows, day by day in time order, then what you
   changed.

Say it is up to date only after step 5, and name anything still open from step 4.

## Overlaps

- Two events at the same time clash only when both need the owner there. An event the owner only needs to know
  about (a delivery, someone else's flight) does not clash with a meeting.
- Raise a real clash once, naming both events. Do not raise one the owner has already answered; record the
  answer in the event's description.
- Invent no scheduling hours, buffers or conflict rules.

## Other people

- Whether guests are told depends on the calendar connection. When a result's invitations.sent is true, the
  provider told them: send no second invitation. When it is null, it is not confirmed, but the calendar
  usually tells them itself: send no second invitation, and tell the owner it is not confirmed, never that
  it was or was not sent. When it is false, the guests are only saved on the event: propose a message or
  email to them. RSVPs are sent by the provider; which sender or inbox email uses is Email Management's
  concern. A result's guests map says per guest whether the invitation was sent, pending or failed. When a
  calendar is listed with guest_invitations: synced_service, another service supplies its guests: make a change
  with guests through that account's own connection.
- Ask the owner before you accept, decline or propose a time on their behalf, unless they already told you to.
  Reading an invitation accepts nothing.

A change that invites or notifies other people (creating an event with guests, adding or removing guests,
changing or cancelling an event that has guests) goes through `calendar_event_invite`, on every calendar
connection. It waits for the owner's Signoff and makes the call only after approval; the direct tools refuse
such a change and name it.
