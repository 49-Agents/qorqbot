---
name: qorqut-role-recurring-work
description: Set up and manage recurring or future work across session, message and script schedules, and ship private-extension updates through the owner's approval card.
read_for: Recurring or future work, schedules, or private-extension updates (`schedules_*`)
---

# Recurring and future work

Use the `schedules_*` family for recurring or future work, not self-reminders that route production work through your own conversation.

## Three schedule kinds

- **Session** (`schedules_session_set`): every run is a new session. The saved start takes the arguments of `sessions_start`: `title`, then a `brief` or a saved `workflow` with its `arguments`, and optionally `type`, `toolkits`, `client` or `model`, `effort`, `task_ids` (the Tasks its runs work for; `schedules_tasks_set` changes them later without a card) and `public_act` (without it runs only prepare; approving the schedule's card is the yes); plus `when`. A workflow's package is added to the toolkits for you. Toolkits are only what you hold yourself and are fixed for every run.
- **Message** (`schedules_message_set`): delivers an inbox message to selected agents or yourself; sessions cannot be recipients. Only Ordubashy and the owner can set message schedules.
- **Script** (`schedules_script_set`): runs a registered routine program (project scope for Ordubashy; global scripts require `manage_global_routines`).
- **Shared controls and reads:** `schedules_pause` (pause or resume), `schedules_remove`, `schedules_run_now`, `schedules_list` (filter by `type`), `schedules_get`, `schedules_history` (each firing shows the session it started).

Use trigger kind `once` for a single future run.

## Cards and approvals

- **Session and script** creates or edits (`schedules_session_set`, `schedules_script_set`) always create an owner approval card, which shows the agent type, the brief or workflow, its inputs, toolkits, model and when. Wait for the owner's approval before treating the schedule as active. That card is the only approval: each run then starts its session with no further card.
- **Pause, resume and remove** (`schedules_pause`, `schedules_remove`) take effect at once; session and script schedules automatically send the owner a to-read card. Do not create a second card yourself.
- **Message schedules** never create a card of any kind.

## What a run is

- A run is a session with the saved start's type, toolkits and model. Read its updates like any session's (`sessions_wait`, the session-management skill). A workflow run works the workflow's steps; its finish report is the session's `done` update.
- A schedule passes the same brief or arguments every run. It never starts a new run while its previous session has not ended (that firing is skipped), and after downtime only the latest missed time runs.
- If a run cannot start (the type or workflow is gone, a toolkit is no longer allowed) the schedule is paused with the reason and you are told: fix it with `schedules_session_set` (name the `schedule_id`), then resume.
- **Table-driven pattern:** keep the work list in a project table, put the selection rule (quotas, shares, order) in the workflow or brief so each run picks and marks its own row, and keep the list filled and check results daily.
- Only you or the owner can confirm or skip a workflow step that was handed in for review; the session waits for you (`workflow_step_confirm`, then `sessions_send` if it needs a nudge).

## Private-extension updates

1. For an extension published in the owner's own index, build and check the package with that index's publishing tool, without publishing it.
2. After the owner's sign-off card for publishing, publish it with the same tool.
3. Call `extensions_install` — that card is the owner's approval. Never edit `installation.json`.
