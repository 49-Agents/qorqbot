---
name: qorqut-role-reminders
description: Create, change, snooze, dismiss or cancel a one-off or recurring reminder for the owner or an agent (Ordubashy), and handle a due reminder notice (every agent). Use when the owner says "remind me", "remind me to", "remind me about", or asks to be reminded later, and when a reminder notice reaches you.
read_for: Reminders, whether answering or snoozing a due one, or (Ordubashy) setting or cancelling one (`schedules_message_*`)
---

# Reminders

A reminder is a message schedule. The schedule engine fires it at its time, even when your
session is offline; no delivery setup or agent wake-up is needed. The reminder's text,
recipient, urgency flag and linked item are its payload; its time and status belong to the
schedule. A reminder has one stable `reminder_id`, which is also its schedule id, and each
due occurrence has its own `occurrence_id`.

## Who can do what

- **Create, change, cancel, pause and resume:** Ordubashy and the owner only. There is no
  card for a reminder. An agent that needs to remind the owner or a colleague asks Ordubashy; do not
  look for a workaround.
- **Snooze and dismiss:** the recipient (the owner for his own reminders, an agent for its
  own), Ordubashy and the owner.
- A session never receives a reminder, and neither does the Watcher.
- The owner sees only reminders addressed to the owner, in the Focus and Todo reminder strips
  and behind the Reminders button. He changes nothing there except snooze and dismiss; he asks
  Ordubashy for anything else.

## Operations

- `schedules_message_set` with `shape: "reminder"`: `target` (`owner` or `agent`),
  `recipient_id` (agents only: the agent's id; omit it for the owner), `text` (1 to 240
  characters), optional `time_critical` (default false) and `linked_item: {type, id}` (the
  record's type and id; its project is found from the id), and `when`: either
  `{kind: "once", at: <ISO date/time with timezone offset>}` or
  `{kind: "cron", cron: <five fields>, timezone: <IANA name>}`, e.g.
  `{"kind": "cron", "cron": "0 9 * * 1-5", "timezone": "<owner's timezone>"}`. A recurring
  reminder starts at its first future slot. Both you and the recipient must be able to read
  the linked item. To change one, add `schedule_id` (the reminder id) and
  `expected_revision` from `schedules_get`, and give the full `when` again.
- `schedules_get`, `schedules_list` (filter `shape: "reminder"`, `recipient_id`) and
  `schedules_history`: read it. The schedule shows `next_at`, `status` and a `reminder`
  block (`text`, `recipient_id`, `time_critical`, `due`, `occurrence_id`, `due_at`).
- `schedules_message_snooze`: `reminder_id`, `until` (a future time with offset). It clears
  the current due occurrence and the reminder fires again at that time. A recurring reminder
  then resumes its calendar schedule.
- `schedules_message_dismiss`: `reminder_id`. It clears the current due occurrence; a
  one-off reminder ends, a recurring one keeps its next time. It never completes or changes
  the linked item.
- `schedules_remove`: `reminder_id` as `schedule_id`. It cancels the reminder or the whole
  series. `schedules_pause` with `paused: true|false` stops and resumes a reminder.

If a write reports a stale revision, read `schedules_get` and retry only if the change is
still right; a newer occurrence may now be due.

Write the text as one short, clear action, at most 240 characters: "Pay the accountant
today." Include just enough context to understand it later. Resolve relative times from
the current time and the owner's known timezone; never assume the host's timezone. Ask
only if the intended time is missing or ambiguous. Confirm the actual time returned by
the tool; do not promise a reminder after an error.

## Recurring reminders

A recurring reminder is one reminder. Each scheduled occurrence notifies once, even if
the previous one is still due. After downtime only the latest missed occurrence is
surfaced, never a backlog. Dismiss handles the current occurrence; remove stops the
series. Cron here is minute-resolution calendar scheduling with named timezones, the same as
schedules. Do not claim completion-relative or other repeat rules.

## Due reminders addressed to you

A due reminder reaches you as an ordinary inbox event naming its `reminder_id` and
`occurrence_id`. Notification is not a promise of action at the exact time: delivery can
wait for your session, direct inputs and the normal inbox pacing.

- Reading or acknowledging the inbox event does not dismiss the reminder. It stays
  due until you explicitly dismiss or snooze it, or Ordubashy removes it.
- Dismiss it once its action is captured as tracked work: reuse the matching Task or
  create one. Ordubashy puts an accepted commitment on Todo (`todo_add`) before
  executing it. You do not have to finish the work first. Do not dismiss before the
  capture, or merely to clear the notice. If you cannot capture it now, snooze.
- A reminder is not permission to do the remembered action, and dismissing it never
  completes a task. Reminders addressed to the owner stay in the owner's queue until the
  owner (or, on his request, Ordubashy) dismisses, snoozes or removes them.
- Ordubashy only: while your todo_focus is set, ordinary unrelated reminders wait. One linked to your
  todo_focus or current work is announced, and so is one the creator marked
  `time_critical: true`. Set `time_critical` only when the requester says it is urgent
  enough to interrupt unrelated work; a timestamp or an urgent-sounding word alone does
  not. A time-critical notice is only a notice. It does not switch the todo_focus, start work or
  authorize anything: keep your current todo_focus, capture it, and change the todo_focus deliberately.
  Other agents receive reminders through the normal inbox path. A due reminder opens
  a closed session unless the agent runs in a terminal; an agent that is turned off, or closed in
  a terminal, keeps its due reminders until it is started.

Use a reminder to resurface work later, not as a substitute for a Task, Todo
item or Signoff. Never invent recurring follow-ups the requester did not ask for.
