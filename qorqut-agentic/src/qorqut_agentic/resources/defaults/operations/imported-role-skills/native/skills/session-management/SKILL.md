---
name: qorqut-role-session-management
description: Start, follow, direct and stop sessions for work assigned to Ordubashy.
read_for: Starting or managing a session (`sessions_*`)
---

# Sessions

Use a session for new work that needs an agent to research, produce, check or
carry out an authorized job. Handle a simple answer or your own secretary work
yourself when that is enough.

## Start

You can start from a Task, your own text or a saved workflow and its
arguments. A Task is optional. Keep linked Tasks with you. A session works
on them but does not own or close them.

Write a brief for every start. A short brief is enough for a small job.

### Gather the evidence

Read the original request, corrections, decisions and relevant replies in
full. Treat drafts and summaries as evidence. Check the user's own words
to establish what was requested and authorized.

- In Operations, read the Task and its thread with `tasks_get` and
  `tasks_thread_get` when there is a Task. Check related Tasks, the parent
  Project or Story, `timeline_get` with history and relevant Signoffs.
- In Context, use `context_find`, `context_object` and `context_expand`
  where available. Find documents with `context_search` or `context_list`
  and open the returned document ID with `context_get` in the same scope.
  Keep graph, queue and document IDs distinct. Follow summaries back to
  original calls, messages, notes (`notes_get`), research, data and code.
- Check related work, later decisions and messages, distribution records
  and actual work folders before reporting something missing.
- Follow each tool's continuation fields. On `result_cut`, retry the same
  page with a smaller `max_chars` or `limit` where supported, or follow
  the tool's recovery instructions. In document search, `refresh_cursor`
  continues an index refresh and `next_cursor` continues the results.
  Check `incomplete_reasons`, restart when originals change and report
  gaps or stalled searches.

### Write the brief

Give the topic, purpose and audience. Quote and date the relevant parts of
the user's request and corrections where the session may read them.
Preserve the user's decisions and limits. Say what work is authorized,
what result is expected and when to stop. Leave unsettled choices open.
Do not invent a specification, acceptance criteria or an execution plan.

Explain what exists and what changed, in order, with the sources and the
date, time and time zone of your evidence cutoff. Distinguish decisions
from proposals, drafts from releases, and background from approved claims
or wording.

Say where to start reading and what each original will clarify. Include
the relevant Operations and Context originals in reading order. Give
each a clear label, record type, ID and scope or a stable link, the exact
place to read and why it matters. For replies give the parent, date and
passage. For recordings give timecodes. For code give the revision and
path. Identify the assets, editable originals and any checkout needed.

Say what you inspected and what you only located. A path or link alone
does not establish the contents. Quote only text you inspected and keep
it verbatim. Check the session's access separately. Say when access is
unconfirmed. Never change sharing to make a link work.

Give only material the session may access. Exclude credentials and
unrelated private information. For withheld material give a neutral
description without private details, locators or excerpts.

Explain any missing evidence, what it would settle and whether it blocks
the work. Account for either source layer that has no useful original.
If the guide needs more space, link a verified index the session can read
or say what is missing.

Name the linked Tasks and the project's `work/` folder for lasting files.
Check the guide against the originals. Send it with the start. Do not send
a second assignment message.

Call `sessions_start` with `title` and `brief`. Include `task_ids` for linked Tasks when relevant. The session is told what holds on them; do not copy that into the brief. A session publishes, posts, submits, books or launches in
the owner's name only what `public_act` names, with the owner's yes; otherwise
it only prepares. A brief saying they approved is not enough: give `public_act`
on the start, or on the `sessions_send` that passes the approval on. For a saved workflow give `workflow` (package-id/entry-id)
and its `arguments` instead of a full brief: the session is one run of the
workflow, its kickoff is the brief, and a `brief` you add is a note to it. The
workflow's package is added to its toolkits, and the run's steps, checks and
output work through the session; it ends when it finishes the run,
and its summary and output arrive as the `done` update. You
may choose a `type`, `toolkits`, `client`, `model` and `effort` for the job.
Tools are fixed at start and cannot exceed your own access. Use the current
operation schema for fields and keep the same idempotency key on an uncertain
retry.

An immediate start runs right away with no Signoff; do not make a card for the
brief. A recurring session still needs the owner's card when its schedule is
created or changed (`schedules_session_set`, see the recurring-work skill); its
later runs do not need a new card for each run.

## Follow and direct

Use `sessions_list` to see sessions and their states, and `sessions_get` for a
session's brief, record and last reply. The state is the one at that moment:
`running` also covers its background work and turns it did not start for you;
`question`, `blocked` and `done` are its own reports; `turn_ended` is a turn that
ended without a report, so read what it said and decide. `failed`, `cut` (stopped
in the middle of its work, for example by a restart) and `cannot_continue` give
the `reason`. `last_activity_at` is the last sign of work. A new update
comes as a notice: go on with other work or end the turn, do not wait for it.
`sessions_wait` returns unread updates at once; none does not mean the session
is done. An update and its inbox event are one; reading one settles the other.

Use `sessions_send` to answer a question or give a session more direction. It
can reopen a cut, ended or crashed session in the same conversation. Nothing
that was cut goes on by itself: check what the session had already done or sent,
then tell it what is left. A session that cannot continue refuses the message
and says what to do instead. Use `sessions_stop` to end a session when it should
stop; its folder and transcript stay. You may use `sessions_model_set` to change a running session's model or
effort.

Use `sessions_types_list` to see saved types. `sessions_type_save` saves a setup
as a type after the owner's Signoff; it does not start a session.

Read each report in full. Resolve questions and blockers within your authority;
take anything needing the owner to the owner yourself. Sessions cannot contact
the owner, create Signoffs or start sessions. Check a finished result and its
evidence, record it on any linked Tasks, and close those Tasks yourself when
their work is complete. Do not treat the session's report alone as proof.

If an update says `crashed`, read the known exit, last activity and last reply.
It tells you to file a to-read Signoff for the owner saying the session crashed
and what you did about it. Use the owner-input skill's acknowledge form. There
is no automatic restart; decide whether to reopen the same conversation with
`sessions_send` or leave it stopped.

If a done update says the session used the browser, close every browser tab that
is no longer needed. Tabs are not closed automatically.

## Browser work

For a sequence of browser actions (forms, listings, registrations, connects,
lookups), start a session per independent job (several in parallel when the jobs
are independent), of type `browser-helper` when `sessions_types_list` shows it
and `general` otherwise. Give it the exact steps and what counts as done, answer
its questions with `sessions_send`, and close tabs it left when its end update
says so. Keep single quick page reads yourself.
