# Shared reminders

A reminder is a **message schedule** of the unified scheduler. The reminder service (`app/qorqut/reminders/`) keeps the
reminder's payload (text, recipient, creator, authority, link, `time_critical`, the current due occurrence) and its delivery,
snooze and dismiss history; the schedule engine (`app/qorqut/schedules/`) owns its timing and status (`when_json`, `next_at`,
active, paused, ended). The reminder and its schedule share one id. The engine only claims an occurrence when the time comes;
the reminder pass then publishes it. The service never sends anything itself. Delivery is the separate `ReminderDelivery`
adapter (`reminders/delivery.py`), which writes the existing agent inbox event, or the outbox row of the owner's transport,
inside the same transaction. The one owner transport is the built-in Telegram extension's, and it counts only while Telegram is
ready: an owner reminder of an installation that has not set Telegram up stays pending and visible
(`owner_transport_not_installed`).

## Operations

All are ordinary `schedules_*` operations (MCP and the owner HTTP `POST /root/operations/<name>`). Writes take the standard
idempotency key. **There are no cards for reminders.** The earlier `reminders_*` tools, `owner_reminder` and
`owner_reminders_list` are gone with no wrapper (`retired_operations.REMOVED`).

| Operation | Arguments | Who |
| --- | --- | --- |
| `schedules_message_set` with `shape: "reminder"` | `target` (`owner`/`agent`), `recipient_id` (agent only), `text` (1-240), `time_critical`, `linked_item {type,id}`, `when` (`once` at, or `cron` + timezone); to edit add `schedule_id` and `expected_revision` | Ordubashy, owner |
| `schedules_message_snooze` | `reminder_id`, `until` (future, with offset) | recipient, Ordubashy, owner |
| `schedules_message_dismiss` | `reminder_id`, optional `occurrence_id` (the occurrence the caller saw: a stale one is refused with `invalid_transition` and nothing is closed; the owner's Done button always sends it) | recipient, Ordubashy, owner |
| `schedules_remove` | `schedule_id` (the reminder id): cancels the reminder or series | Ordubashy, owner |
| `schedules_pause` | `schedule_id`, `paused`: pause or resume (resume keeps the cursor) | Ordubashy, owner |
| `schedules_list` / `schedules_get` / `schedules_history` | `shape: "reminder"`, `recipient_id` and `due: true` (an open occurrence on a schedule that has not ended) filters on the list | Ordubashy, owner (the Watcher reads reminders at Global only) |

A reminder schedule's view carries a `reminder` block: `reminder_id, target, recipient_id, creator_id, project_id, text,
time_critical, linked_item, due, due_at, occurrence_id`. The Project inventory reads the owner's reminder of one scope straight
from its row and schedule (a host read, no tool).

## Who may do what

* The **installation owner** and the **configured Ordubashy** create, edit, cancel, pause and resume every reminder and may
  name any valid recipient. Nobody else does: another agent that needs a reminder asks Ordubashy.
* The **recipient** (the owner, or an agent for its own reminder) snoozes and dismisses it, as do Ordubashy and the owner. The
  owner's dashboard keeps exactly these two buttons.
* **Sessions never receive a reminder**, and neither does the Watcher; the Learning Applier has no reminder tool at all.
* Humans other than the owner, system principals and delegated identities cannot use the operations. The engine's normal tool
  policy applies on top (an explicit deny wins).
* A **valid recipient** is the active owner, or an active agent that can act in the reminder's scope (a Global reminder needs
  an active Global agent; a project reminder needs an agent allowed in that project).
* A `linked_item` must be readable by both the person making the change and the recipient when it is set. A read shows the
  reference and its label only to a viewer who can read the item right now; otherwise `linked_item` is null and
  `link_available` is false, so an unreadable reference is never presented as authorized.
* **Provenance and delivery authority.** `creator_id` is the immutable origin. A separate `authority_principal_id` (initially
  the creator; the creator for an imported legacy row) records who last authorized the schedule or recipient: a real
  schedule, recurrence or recipient edit, or a snooze, sets it to the authenticated actor. A text, link or `time_critical`
  edit leaves it alone and creates no new occurrence. `creator_id` is never relabelled, and readdressing a reminder gives the
  original creator no authority over the new recipient. This is internal provenance: no operation argument or result field
  carries it.
* **Delivery gate.** An occurrence is deliverable only while all of these hold: it is still the reminder's current due
  occurrence, the recipient is still a valid recipient, the authorizing principal is still the owner, Ordubashy, or the
  recipient agent itself and `schedules_message_set` is not denied for it, and the saved linked item (if any) is readable by both the
  authorizing principal and the recipient through the existing item resolver (failing closed when it cannot be resolved).
  `current_occurrence` (publish and Telegram admission) and `visible_occurrence` (reading the inbox event) apply the same rule.
  When it fails the due reminder and its pending delivery are kept, nothing is sent and nothing is dismissed or retried, and
  delivery resumes if access is restored; `visible_occurrence` returns nothing rather than a notice with the link removed.
  The owner can still see and cancel the reminder.
* **Replay.** A saved result of a reminder write is returned again only while the caller is still permitted the operation, still
  reaches the saved reminder (an agent no longer reaches one readdressed away from it) and can still read the linked item the
  saved view carried; otherwise the replay is refused.

**Owner dashboard.** The dashboard only reads reminders, apart from the owner's own Later and Done. It has no create, edit or
cancel control: the owner asks Ordubashy. It lists what is due with one `schedules_list` call (`shape: "reminder"`, `due: true`,
`recipient_id` = the owner, from Global so every scope is read) every 30 seconds, reads one with `schedules_get`, and writes only
`schedules_message_snooze` (`reminder_id`, `until`: the notification's "In 1 hour" and "Tomorrow", and **Later** on the reminder, the same menu every waiting
card has) and `schedules_message_dismiss` (`reminder_id`, `occurrence_id`: "Done"). A Done that is refused says why under its row. A due time-critical reminder still shows its
card until it is handled and rings and notifies the desktop. A write that may not have arrived is kept in memory and offered for
retry with the same request key. The Scheduled tab reads reminders from the `schedules` and `reminders` tables; history is each
`reminder_occurrences` row once, plus engine firings that did not claim.

**Scope.** The shared `schedules_*` tools take an optional `scope` (`global` default, or `project`); a project-scoped reminder or broadcast belongs to that project. Session schedules stay Global and are refused from a project.

**Agents have no filtered read.** An agent cannot list or read its own reminders; a due reminder reaches it as an inbox event carrying the reminder id, which is all `schedules_message_snooze` and `schedules_message_dismiss` need.

## Lifecycle

* A reminder is one payload row plus one `schedules` row with the same id. Every occurrence is an immutable
  `reminder_occurrences` row with its own `occurrence_id` and at most one delivery receipt. The schedule's `revision` is the
  one a client sends as `expected_revision` when it edits.
* **One-off** (`once` at, with offset, in the future) fires once, then waits as a paused schedule (reason `finished`) with its
  occurrence open until it is dismissed (schedule ended) or snoozed (schedule active again). **Recurring** (`cron` +
  timezone) uses the scheduler's cron rules and repeated-wall-time (fold) handling; there is no second parser. The first
  boundary is the first future slot at creation or edit.
* One occurrence is kept per repeating reminder: if a new slot arrives while the previous one is still due, the older one is
  superseded. After downtime only the **latest** eligible occurrence is created.
* **Snooze** defers to a future time, closes the current occurrence and fires again at that time as a normal due slot; a
  repeating reminder then resumes its calendar. **Dismiss** clears the current occurrence only (a repeating reminder stays
  active; a one-off ends) and never completes a linked task. **Cancel** (`schedules_remove`) ends the whole series. Reading,
  opening or acknowledging a notice never dismisses it.
* An edit that changes the time, recurrence or recipient discards the pending delivery (the old occurrence is closed); a text,
  link or `time_critical` edit creates no duplicate occurrence.

## The due pass

`ReminderService.reconcile(uow)` publishes pending occurrences; it no longer selects due reminders (the schedule engine claims them). It is called by the inbox reconcile hook (about every 3 seconds, in its write transaction, after
the Task snoozes). Delivery uses the indexed probe `reminder_occurrences_pending`. A pass is bounded to
5 publishes per recipient, 25 publishes and about 1.5 seconds. Each publish runs in a
savepoint, so one failing row is deferred (30 seconds doubling to 15 minutes) and
never aborts the others or the rest of the hook. Fair per-recipient batching keeps one unconfigured recipient from starving
the rest. `delivery.publish(uow, payload)` returning `None` keeps the occurrence pending (for example Telegram is not set
up, so the owner has no transport); a receipt (`{kind:'inbox',event_id}` or `{kind:'telegram',outbox_id}`) is stored once and
never replaced.

Known limit: the Routines slot search walks minute by minute, so a very sparse calendar (for example a yearly date) costs up
to a second or two of CPU under the writer when it is created, edited or fires. Results are memoized per minute.

## Default daily browser cleanup

Browser cleanup reminders are **on by default** for all active registered Global agents: Ordubashy, workers and the Learning
Applier, on either supported runtime. The owned inbox pass enrolls existing and newly registered agents automatically. It
does not require Ordubashy to maintain the roster. Fresh reminders repeat every 24 hours in UTC, at a stable per-agent minute
between 04:00 and 04:59. They are ordinary, nonurgent inbox reminders; they do not start stopped agents or interrupt browser
work. An offline agent handles its pending reminder through normal session delivery when it resumes.

The instruction is to close only the agent's completed-work tabs, preserve owner/pinned/active/unsaved/uncertain tabs, use
authorized controls, skip stopped or busy browsers, save safe URLs and log results. Browser permissions remain unchanged.
There is no blanket tab-age rule, browser restart, cookie clearing or deterministic tab-closing job.

Snooze or dismiss the reminder, or ask Ordubashy to **cancel** it (`schedules_remove`). Cancel is the persistent opt-out for that
agent; dismissal clears only today's occurrence. To re-enable a cancelled series, ask Ordubashy to create it again with
`schedules_message_set`. An edited reminder is never silently restored to the default. If a series is intentionally
repurposed or readdressed, enrollment still counts as
handled, so a replacement is not forced on the original agent. Inactive agents receive nothing under the existing recipient
gate; retiring and reactivating an agent does not erase its cancellation.

Enrollment is stored once in `browser_cleanup_enrollments`, referencing the normal reminder. Creation and enrollment are
atomic. A bounded pass examines at most ten un-enrolled registrations and stops between agents after 250 ms; a rolling cursor
prevents malformed/denied registrations from starving later ones. It runs after due delivery, and a failed agent rolls back
individually. Runtime construction, schema inspection and migration do not create reminders or launch agents.

An existing owner-created reminder beginning `Daily browser cleanup:`, linked to an owner-created Global task titled
`Daily browser tab cleanup for all agents`, is adopted without changing its ID, text, schedule, timezone, cancellation,
snooze, link or provenance. This includes the manually configured cleanup series. Two matches are ambiguous: enrollment
waits for the owner to resolve the duplicates rather than creating another. Once adopted, later text/link edits are retained.
New agents also link to that standing task when it is uniquely identified, open and readable by both owner and recipient;
otherwise the default reminder carries its own cleanup instructions without exposing an unreadable task.
Ordubashy should honor cancelled cleanup reminders rather than recreating them during a coverage check.

The enrollment table and its retention triggers are part of the target schema. Enrollment links, like reminders, are
private operational state and excluded from general Git history.

## Removed tools

`reminders_create/get/list/update/snooze/dismiss/cancel`, `owner_reminder` and `owner_reminders_list` are in
`retired_operations.REMOVED`: a saved override naming one is read without it, a role file naming one is skipped, and an upgrade
is never refused. A queued legacy Telegram outbox row is admitted by the `reminders_schedules` migration.
