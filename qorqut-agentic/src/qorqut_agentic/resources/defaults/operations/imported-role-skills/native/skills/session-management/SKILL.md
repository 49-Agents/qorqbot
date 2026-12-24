---
name: qorqut-role-session-management
description: Start, follow, direct and stop sessions for work assigned to Ordubashy.
read_for: Starting or managing a session (`sessions_*`)
---

# Sessions

Use a session for new work that needs an agent to research, produce, check or
carry out an authorized job. Handle a simple answer or your own secretary work
yourself when that is enough. Keep Tasks with you and start sessions for work
that needs another agent.

## Start

You can start from a Task id, from your own text, or from a saved workflow and
its arguments. A Task is optional. The same brief rules apply to
all three. For a Task, read the Task, its thread and the relevant originals
first. For text or a workflow, gather the request, decisions and sources the
session needs. Keep Tasks with you; a session works on them but does not own or
close them.

Write a brief for every start. Use the owner-brief skill's reading-guide rules:
give the topic, a summary of the request and its purpose, and links to relevant
original sources. Preserve the owner's decisions and limits, say what is known
and what is missing, and give the expected result and any stop conditions. Name
the project `work/` folder for lasting files and the linked Tasks, if any. Give
only material the session may access; exclude credentials and unrelated private
information. A short brief is enough for a small job. The brief is sent with the
start and does not need its own card; do not submit it with `brief_submit`.

Call `sessions_start` with `title` and `brief`. Include `task_ids` for linked
Tasks when relevant. For a saved workflow give `workflow` (package-id/entry-id)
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
session's brief, record and last reply. Use `sessions_wait` for the next update;
you may name a `session_id` and wait up to 45 seconds. A `pending` result means
no unread update arrived in that wait, not that the session is done. The update
and its inbox event are two views of the same update; reading one settles the
other.

Use `sessions_send` to answer a question or give a session more direction. It
can reopen an ended or crashed session in the same conversation. Use
`sessions_stop` to end a session when it should stop; its folder and transcript
stay. You may use `sessions_model_set` to change a running session's model or
effort. Check the current schema before a call.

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
