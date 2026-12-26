# Owner input and Signoff notifications

Signoffs is the owner-response inbox. `input_request` extends the existing
`internal_change` and `platform_action` categories without changing their exact
approval or execution bindings. The shared application, SQLite, existing MCP,
and dashboard HTTP transports remain authoritative.

For editable content, use [Draft reviews](DRAFT-REVIEWS.md): the same input
request lifecycle with owner-edited fields, saved versions, and Approve or Reject.
Approving a draft is the owner's yes to its text; an action with its own approval card still needs that card.

## Agent operations

`signoffs_input_create` takes a stable `request_key`, a `form`, optional
`attention`, optional `scope: global`, and the usual mutation idempotency key.
Global input requires registered ecosystem scope and `read_global_context` as
well as the operation grant. An agent without `read_global_context` cannot choose a different project
or route its request into Global. Human input creation follows current owner
mutation policy. Creation does not need an approval to ask a question.

```json
{
  "request_key": "supplier-choice",
  "form": {
    "kind": "question",
    "response_policy": "owner_only",
    "title": "Which supplier should we use?",
    "explanation": "I recommend the first supplier because stock is available today.",
    "selection_mode": "single",
    "selection_required": true,
    "notes_required": false,
    "choices": [
      {"id": "first", "label": "First supplier", "explanation": "Available today."},
      {"id": "second", "label": "Second supplier", "explanation": "Lower price; delivery next week."}
    ]
  },
  "attention": {"notify": true, "blocking": true, "reason": "Ordering waits for this choice"},
  "idempotency_key": "a-unique-command-key"
}
```

`selection_mode` is `none`, `single`, or `multiple`. Choice-based forms have 2–26
choices with unique IDs, one/two-word labels, and explanations. `selection_required`
accepts either a selection or a nonblank written alternative; `notes_required`
requires text. All text and choice counts are bounded by the installed JSON
schemas. The owner can always supply notes.

### Several questions, one Done

Use `schema_version: 2` when each question needs its own choices. Existing
`draft_review` forms remain appropriate for editable content and text
questionnaires with prefilled fields or saved versions.

```json
{
  "request_key": "workshop-arrangements",
  "form": {
    "schema_version": 2,
    "kind": "question",
    "title": "Confirm the workshop arrangements",
    "explanation": "Answer these together before we prepare the final plan.",
    "response_policy": "owner_only",
    "questions": [
      {
        "id": "room", "prompt": "Which room?", "selection_mode": "single",
        "choices": [
          {"id": "main", "label": "Main room", "explanation": "More space."},
          {"id": "small", "label": "Small room", "explanation": "Quieter setting."}
        ]
      },
      {"id": "details", "prompt": "Anything else?", "selection_mode": "none", "required": false}
    ]
  }
}
```

Supply 1–10 questions with unique IDs, prompts up to 200 characters, and an
optional explanation. `selection_mode` is `none`, `single`, or `multiple`;
choice modes need 2–26 choices whose IDs are unique within that question.
`required` defaults to true and accepts a selection or a written alternative.
`notes_required` defaults to false and requires text when that question is
answered; an optional question may still be skipped entirely. Version 2 only
supports `kind: question` and owner-only responses. Legacy top-level selection
and draft fields cannot be mixed into it. The normalized form must fit 64 KiB.

One **Done** button submits the whole form. Before that, edits are local to the
browser session, shared across Signoff views and retained during polling; a
full browser reload loses them. They do not update the Signoff, notify an agent,
or release linked work. Each written answer permits 8000 Unicode characters,
with at most 32000 across the form and 64 KiB for the normalized answer array.

The same `/respond` endpoint takes the four binding/idempotency fields below
plus `answers`, containing exactly one entry for every question, including
skipped optional questions:

```json
{
  "answers": [
    {"question_id": "room", "selected_choices": ["main"], "notes": ""},
    {"question_id": "details", "selected_choices": [], "notes": ""}
  ]
}
```

Do not also send top-level `notes`, `selected_choices`, or `draft_values`.
Validation completes before any write. The server stores one immutable
`decision` with `schema_version: 2` and ordered `answers`; each includes the
submitted fields, `status: answered|skipped`, and a conversation `message_id`.
Text is retained verbatim. Reordered answers and selections normalize to the
same retry hash. A lost response is retried with the same body and key; a stale
binding requires rereading and a new deliberate submission. Telegram replies
remain comments and reactions cannot complete a grouped form.

Same proposer + scope + request key deduplicates an outstanding identical form;
a changed form is rejected rather than altering a question behind a draft.
An unchanged repeat does not advance the response revision or reminder timer.
Withdraw an obsolete question with `signoffs_input_cancel` before replacing it.
The old row remains available through scoped reads. Cancellation is restricted
to its proposer or the owner and cannot cancel a prepared platform action.

`signoffs_attention_set` replaces notification settings on the proposer's own
pending signoff, including prepared approvals. Owners may also set them.
Active ecosystem Ordubashy may additionally reprioritize other agents' accessible
pending signoffs. This is attention-only authority; cancellation, answers,
approvals and execution controls do not expand. Owner snoozes are preserved.
The settings are `notify`, `urgent`, `blocking`, `reason`, and optional timezone-
aware `deadline`. Switching `notify` on sends one message within a minute; urgent and
blocking ones repeat hourly. The result's `notification` says what is sent and when.
A card that waits longer than a day is in the daily summary, also with `notify` off.
Urgent/blocking requires a reason. Deadline is explanatory
metadata; it does not silently escalate priority. Omitting attention on a
repeat input creation preserves the existing settings.

### Read and acknowledge

`form.kind: acknowledge` is an input request that asks nothing. Ordubashy uses it
to put a report or document in front of the owner and to record that they read it;
the daily report is one. The engine enforces what makes it different:

- Only the active ecosystem Ordubashy may create one. Workers and the owner are refused.
- `selection_mode` is `none`, with no choices, no required notes and no draft fields;
  `response_policy` is always `owner_only`, so it is never routed to management.
- It is never a dependency: `source` is refused at creation and `signoffs_source_link`
  refuses it, so no Task or record shows Needs your input because of it.
- `report_task: {id}` is optional and names the Task the report belongs to
  (its project is found from the id); a report about no Task omits it. When it is given,
  the caller must be able to read that Task, which may be closed; a Global report names a Global Task and a project
  report a Task of the same project. One Task may hold many reports. The link is its own
  table (`signoff_report_tasks`, one row per report), separate from `signoff_source_links`,
  and changes nothing on the Task. It follows the Task when the Task moves between
  projects. Other input kinds refuse `report_task`. A report under the same `request_key`
  for a different Task, or for none where the pending one has a Task, is a `request_conflict`; a replacement carries its own Task.
- `urgent` and `blocking` are refused. `notify` defaults to true and produces one
  individual delivery when the item is posted. It is not repeated and is not part of
  the daily summary. An owner snooze delivers it once more when the snooze ends.
- The response has no choices. `respond` refuses choices but accepts one optional comment
  (dashboard `body.notes`, stored as a Signoff note, `decision.message_id` and `decision.notes`);
  the item becomes `answered` and reads as `decision_state: acknowledged` with or without it.
  The proposer receives one `response_submitted` event, carrying the comment, not a second
  `note_added` event. The event records the comment's note id (`response_note_id`, hinted as
  `has_owner_note` in `inbox_list`); `inbox_acknowledge` then requires `note_refs` naming that
  event and `decision.message_id` (or `reviewed_history: true` for an older event whose note
  cannot be determined), checks the whole batch before clearing anything and leaves blank
  acknowledgements, other events and already acknowledged deliveries as before.
- Creating one with the `request_key` of a pending one and different content cancels
  the pending one and creates the new one in the same transaction; the new preview
  records `replaces_id`. Questions and draft reviews keep `request_conflict`.

The explanation (up to 8000 characters) is rendered as Markdown in the dashboard. A
longer document is a file linked from that text. The owner's comments are the
Signoff's private conversation with Ordubashy, which is independent of
acknowledging. Read models count these apart from decisions: `GET /api/me/attention`
and `dashboard_summary_get` report `to_read` and leave them out of `signoffs` and
`total`; `signoffs_list` adds a `to_read` count beside `counts`, and every Signoff
row carries `input_kind`; a report's row also carries `report_task`
(`{type: 'task', id, project_id, title}`, null for a report with no Task).

## Responses and history

The owner posts to `/api/project/<slug>/signoffs/<id>/respond` or
`/api/root/signoffs/<id>/respond` with `proposal_revision`, `payload_hash`,
`expected_status_revision`, `idempotency_key`, `notes`, and `selected_choices`.
Only an active authorized owner can answer; agents cannot use the response
endpoint through MCP. Input requests move from pending to answered atomically.
Required answers, membership, cardinality, duplicates, stale revisions and
idempotency conflicts are validated before accepting a response.

Approval and rejection retain nonblank feedback verbatim (up to 8000 characters);
input responses retain notes and selected choice IDs. `decision` includes actor
and timestamp. Submitted decisions are immutable in SQLite. Input responses
never create apply receipts or run a prepared action; approve/reject reject an
input request. Existing approval and execution semantics remain unchanged.

Agents retrieve answers with `signoffs_get` and `signoffs_list`; `responded: true`
filters saved decisions. A tool that names one Signoff takes `signoff_id` alone:
its review scope is found from the id
([details](GLOBAL-TASKS.md#finding-a-signoffs-review-scope-from-its-id)). The dashboard offers Waiting and Responded. Reading is
not acknowledgment, and drafts are not submitted. The proposer receives one
`response_submitted` inbox event for a completed response, including a grouped
form. Its per-question conversation notes do not create separate answer events.
Configured native inbox notices may alert an existing session; they acknowledge
nothing and do not start an inactive agent. Answers are not automatically filed
as context, tasks, or Stories.

## Notification lifecycle

`signoff_attention` holds scheduling separately from immutable proposal content.
Urgent OR blocking notified items deliver immediately and hourly until resolved.
A pending blocking Signoff is framed in red in the dashboard: its chip in the
Signoff queue and its row in every Signoffs list.
There are no quiet hours. Any other item is delivered once when its notification is
switched on. One summary at 08:00 `America/New_York` each day lists the items that still
wait: those with their notification on, and every one that has waited longer than a day.
The zone handles daylight saving changes. Empty summaries are skipped. On restart,
missed intervals coalesce into a current delivery rather than replaying a backlog.

The existing Signoff service worker checks notification scheduling every 15
seconds, in short serialized database transactions. Assembly/imports do not start
workers or create deliveries. Each delivery has a stable unique key. A new
reminder replaces an older undismissed delivery for the same item/owner; a new
summary replaces its previous summary and the older deliveries of the items it lists. Delivery reads recheck ownership,
notification settings, pending status and snooze. Answered, cancelled, superseded,
and inaccessible items disappear from pending deliveries without deleting history.

`GET /api/me/attention` returns authorized project totals (pending signoffs plus
incomplete tasks assigned to this human), plus urgent/blocking Signoffs across
projects and Global. Task completion follows configured closed states; archived
and unassigned tasks are excluded. `GET /api/me/attention/deliveries` returns
currently deliverable items. The same owner/scope checks apply to every read.

`POST /api/me/attention/deliveries/<id>/dismiss` takes `{}` and acknowledges only
that delivery, idempotently. `POST /api/me/attention/signoffs/<id>/snooze` takes an
absolute timezone-aware `until` in the next 30 days. Retrying the same future
value is safe. Snooze defers delivery, not resolution or red indicators, and keeps
the item out of the Signoff queue in Focus until its time. Every waiting card has a
**Later** button with In 1 hour, Tomorrow 9:00, Next week and Pick a time, in the
installation's time zone; the card stays `pending` and no agent is told. A card nobody
set a notification for can be put off too, and nothing is sent when it returns. An item
whose notification is on is delivered again when its snooze ends. Normal hourly repetition is automatic and requires no snooze action.

The dashboard polls attention every 15 seconds and on window focus. What waits is on
the strip in Focus: each item says its name while the row has room and is an icon when
it is full. No pop-up card announces a Signoff. An answer the server refuses says why
where it was given: under its row in a list, or on its card, which opens again (an owner
who is typing somewhere else by then gets one line with **Open** instead). A rejection
that needs a reason puts the cursor in the reason box. On a touch screen one tap on a row
decides only Approve, Acknowledge and Done; a question with real choices opens its card.
Project badges include pending urgent/blocking items even when snoozed or notification is off.
The configured [Telegram bridge](TELEGRAM-OWNER-BRIDGE.md) can also deliver Signoff
notifications, and only while Telegram is set up: its posts come from the bridge, which runs only while Telegram is ready and
switched on for an agent: a card for each item with its notification on, and one message for the daily summary. So an
installation that has not set it up gets no post and no notice, exactly as one that never had Telegram. Owner reminders and agent response-inbox delivery are separate.

## Installation and verification

Fresh local preparation and manual startup are the supported path; no numbered migration or automatic host upgrade
is supplied (see [Release worker](release/README.md)). Dashboard assets ship with core. Roles that use input Signoffs
carry the on-demand `owner-input` procedure and the mutation grants; those grants do not expand scope, and a source
change adopts no agent pin. Existing roles remain usable with explicit overrides.

Offline tests cover input/decision integrity, response races, scope,
owner/task counts, reminders, snooze, summary timing, and HTTP/MCP. Dashboard
browser tests exercise notes, fixed choice geometry, keyboard interaction,
response history, badges and cross-project navigation with
synthetic data. No test uses production projects or provider credentials.
