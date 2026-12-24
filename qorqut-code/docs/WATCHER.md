# The Watcher

The Watcher is a built-in agent that notices dropped work so the owner does not have to. Every 4 hours it starts in a
fresh conversation, reads the last 8 hours of the Trace and the records as they stand, and sends Ordubashy one list of
at most 12 items. Each run stands alone: it knows nothing of the runs before it. It is a read-only copy of Ordubashy: it
can read what Ordubashy can read in the operations and context layers, and it can write exactly one thing, its list.

The rules it follows, which nothing here may contradict:

- Same provider as Ordubashy, small model: Haiku on Claude, Luna on Codex.
- Fresh conversation each run. Same own-compaction mechanism as every other agent (nothing to build).
- A read-only copy of Ordubashy: no special skills, no plugins, no extension tools.
- The list goes straight to Ordubashy, at most 12 items, under this note, word for word:

  > From the watcher. Do not trust everything it says: it does not lie, but it is inexperienced and can misunderstand or misrepresent things. Act on this list carefully.

- The note must not tell Ordubashy to check each item himself.
- Stalled work: open with no step for 24 hours. A worker waiting on Ordubashy: 2 hours with no answer.
- It runs every 4 hours and looks back at least 8 hours. Each run is independent of the one before it, and the result
  of every run is stored.

## 1. Role and agent

- Role id `watcher` (`WATCHER_ROLE` in `agents/roles.py` and `qorqut_operations/roles.py`, and one of
  `SUPPORTED_GLOBAL_ROLES`). One active holder at most (not repeatable).
- Role package beside the other three under
  `qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles/watcher/`: `role.yaml`
  (version `1.0.0`, `scope_brief: ecosystem-agent`, `skills: []`, a `default_tool_policy` that allows nothing by
  itself; the rules of §2 decide) and `BRIEF.md` with the text in §5. Listed wherever the other three are listed
  (`agentic.yaml`, `package-sources.json`, `bootstrap/initialize.py` `ROLES`, `agentic/inventory.py`,
  `agentic/installation.py`, `agentic/layout_upgrade.py`, runtime-instruction index for an
  `initial-watcher-assignment` message).
- Display name `Watcher`. Profile `plugins: []`. Not owner-directed (`OWNER_DIRECTED_ROLES` unchanged): the owner
  does not chat with it. `native_chat/opener.py` `offered()` is left as it is (an agent that is not offered cannot
  be started by a run). It shows in the owner's agent list (§4).
- Runtime: the Watcher uses the coordinator's (Ordubashy's) runtime, the way a global worker does in
  `_default_runtime`, and it follows Ordubashy's effective client at launch.
- Model defaults: Claude `("haiku", "medium")` in `CLAUDE_ROLE_DEFAULTS`; Codex `(LUNA_MODEL, "medium")` in
  `ROLE_MODEL_DEFAULTS`.
- Fresh installation: seeded in `bootstrap/initialize.py` next to the Learning Applier.
- Existing installation: `qorqut.migration.package_adoption` gets a fourth idempotent step that creates the Watcher
  when no active holder of the role exists (a row-only step cannot be a state of the store-upgrade chain, and the
  role package is published only by package adoption). One function does the creating,
  `qorqut.watcher.seed.ensure_watcher(runtime, owner_context, *, role_ref)`, used by both the fresh seed and the
  adoption step.
- Assignment brief (`messages/initial-watcher-assignment.md`): "Every 4 hours, find work that was dropped and
  tell Ordubashy. Read only." Scope `global_capabilities`: `["read_global_context"]`.
- The code is the package `qorqut-code/app/qorqut/watcher/`.

## 2. What the Watcher may call

One rule set in `composition/policy.py`, placed with the `before_override` rules so no saved permission map or role
file can widen it. For a caller whose role is `watcher`:

1. Allow `watcher_run_get`, `watcher_promises_list` and `watcher_report_send` (§3).
2. Deny every operation whose catalog `effect_kind` is not `read`, with reason `watcher_read_only`.
3. Deny every plugin tool (`registry.required_plugin_for(name)` is set; the profile has `plugins: []`, the rule is
   the second lock), reason `watcher_core_only`. A contract extension's tools are refused by the existing engine
   gate (`not_in_effect`); a test proves it for the Watcher.
4. Allow the Trace reads (`TRACE_READS`).
5. Allow every other `read` operation with `mcp` exposure that Ordubashy is allowed, by the same route Ordubashy gets
   it (his role-keyed reads and the parity rule), minus `ORDUBASHY_WITHHELD`, minus anything `owner_only`, and minus
   the hidden reads below. The Watcher reads the owner's messages through the Trace (point 4):
   `conversation_history_search/get`, `owner_conversation_get`, `settings_get`, `extensions_list` and the other hidden
   reads are not available to it.
   Exception: `request_user_input` is denied by name (reason `watcher_no_owner_contact`); the Watcher never
   asks the owner anything.
6. Everything else: deny.

The rule sits second in `before_override`, right after `spend_approval.policy_rule`. It gives no decision for `paid_lookups_spend_approval`, which
`spend_approval.policy_rule` alone decides.

Hidden reads: the reads whose handlers refuse the Watcher's role, whatever the arguments. It does not see them (reason
`watcher_handler_refused`). The one list of them is `WATCHER_HANDLER_REFUSED` in `composition/policy.py`.

Trace tools: split `TRACE_READS` out of the Learning-Applier-only gate so the roles allowed are the Learning Applier
and the Watcher. In the handlers (`trace/tools.py`, `trace/instructions.py`) replace `applier(...)` with a check that
accepts the active holder of either role in person (not a delegation). The other `EXPERIENCE_WORK` tools stay
Learning Applier only. Tool descriptions say "Learning Applier and Watcher only."

Nothing else changes for any other role. `_watcher` tools in §3 are denied to every other role.

## 3. Runs every 4 hours and the report

Package `qorqut-code/app/qorqut/watcher/` (`schema.py`, `runs.py`, `operations.py`, `promises.py`), modelled on
`experience/runs.py` and `workflow_runs/runs.py`. It does not touch `experience_runs`.

- Table `watcher_runs`: `id`, `state` (`queued`, `running`, `done`, `abandoned`), `slot`, `window_start`,
  `window_end`, `agent_id`, `conversation_id`, `attempts`, `queued_at`, `started_at`, `seen_at`, `finished_at`,
  `result_json`, `UNIQUE(slot)`. Table `watcher_items`: `id`, `run_id`, `position`, `kind`, `text`, `evidence`,
  `created_at`. One store-upgrade step `watcher_runs` (`migration/upgrade.py` `TRANSFORMS`,
  `operations_history/catalog.py`, `test_migration_upgrade.py`) adds both tables.
- Schedule: cron `0 */4 * * *` in the owner's zone, environment `QORQUT_WATCHER_AT` (`off` disables). `due` runs in
  `service/runtime.py` `reconcile_inbox` beside `experience.runs.due`. No run is queued unless an active holder of
  the role exists. A queued run that is still waiting when the next slot comes is moved to the new slot; runs never
  pile up.
- Window: always the 8 hours before the slot. It does not depend on any earlier run.
- Start: its own `RunSource` on the shared `FreshRuns` driver, stepped from `native_chat/service.py` beside the
  experience step. One Watcher run at a time. It does not block and is not blocked by the Learning Applier's runs.
  A run gets 2 conversations: one whose conversation ends without a report is started once more in a fresh one, then
  abandoned.

### The opening

The kickoff, inside `<qorqut-workflow>`, holds the opening as one line of JSON: `run_id` (the public id, for logs
only), `window`, `reads` (the names of the reads the live policy allows the Watcher), `now` and `ordubashy` (agent id
and name). It then shows the shape of the one `watcher_report_send` call. Nothing of earlier runs is in it.
`watcher_run_get` reads the period, the time now and Ordubashy again; its `run_id` is optional.

### `watcher_promises_list`

A read, for the active Watcher in person while a run of its own is running. The server's list of the promises that
went wrong: inputs handled inside the window and Tasks closed inside it, read only through what the Watcher may read.
At most 50, newest first, with `total` and `more`. Each has a reason:

- `no_disposition`: a clause of a handled input has no disposition.
- `closed_without_proof`: a clause recorded `done` (no proof rule is connected yet, so each one is listed), or a
  tracked clause whose Task was cancelled, or was closed with the clause's outcome unsettled.
- `target_gone`: a `waiting` clause whose Signoff is gone, cancelled, rejected, failed or conflicted.
- `unsettled_on_closed_task`: an unsettled outcome on a closed Task that no listed clause covers.

A settled outcome, and a Task the owner cancelled or approved cancelling, are not listed. No text of the owner leaves
this read.

### The report

`watcher_report_send(items, summary)`: the Watcher's only write (`effect_kind` `records`, `mcp`, no Signoff). Only the
active holder of the role, in person, on its own running run. The host binds the run: the call takes no `run_id`, and
one that sends it is refused with the exact call to make.

- `items`: 0 to 12 objects `{kind, text, evidence}`. `kind` is one of `unrecorded_ask`, `stalled_work`,
  `someone_waiting`. `text` at most 600 characters. `evidence` at most 600 characters: the quoted words with their
  time, or the record id. More than 12 items is refused with a message that says to keep the 12 that matter most.
- `summary` is always needed.
- With one or more items it writes one direct message to Ordubashy the way `agents_message_send` does
  (`inbox_events`, `agent_messages`, `inbox_deliveries`), sender the Watcher, so Ordubashy's normal inbox nudge
  delivers it. The body is composed by code: the note of this document's opening section, word for word, a blank
  line, then the items numbered, each as `{n}. [{kind label}] {text}` and an indented `Evidence: {evidence}` line.
  Kind labels: "Ask with no record", "Stalled work", "Someone waiting".
- With no items it sends nothing.
- Either way it stores the items, marks the run `done` and sets `result_json` (`summary`, item count, message id,
  and the message `body` as sent, or none). Every run is kept: done, with or without items, and abandoned with its
  reason. Nothing deletes them; they are the log of the Watcher's work.
- The receipt: `schema_version`, `saved` (each item as `{clause: "c{position}", kind}`), empty `remaining`, `missing`
  and `conflicts`, `event_state` `handled` and `run_state` `done`.
- A run takes one report; another is refused. A retry with the same `idempotency_key` while the Watcher has no running
  run gets the saved receipt and sends nothing more. In a later run that key is refused.

### After the report, and limits

- The session of a finished run is closed once the Watcher is idle in it, and nothing is opened after it. If the owner
  sent it a message, it closes after that turn, and no sooner than 10 minutes after the owner's open.
- Context limit: a running run whose conversation reaches it is closed and started again in a fresh one. That counts
  toward the 2 conversations; after the second the run is abandoned. The Watcher is never asked for a handoff.
- The owner's compaction request for the Watcher is refused: it keeps no handoff.

### It receives nothing

Only a scheduled run, or the owner, opens the Watcher: each run stands alone, and it has nothing to do with anything
sent to it between runs.

- No inbox notice, attention reminder or extension nudge wakes it or is typed into it, and its `inbox_list` is empty.
  The owner still sees what is pending for it.
- A reminder or message addressed to it is refused. An older reminder makes no event and reads as undelivered.
- It is left out of message and broadcast recipients. A broadcast that names it cannot be saved; one saved earlier is
  not delivered to it.

## 4. What is not built

No dashboard page, no owner-facing card, no Signoff, no change to Ordubashy's instructions.

Dashboard:
the Watcher is in the agents list right under the Learning Applier at the primary size, and its glyph is Ordubashy's look as a tall ellipse with one eye and the same mustache
(`qorqbotWatcherGlyph` in `dashboard/js/core.js`). Its row in Settings sits under the Learning Applier's.

## 5. The Watcher's brief (`BRIEF.md` holds this text)

```
# Watcher

You are the Watcher. Every 4 hours you look for work that was dropped, and you tell Ordubashy. You read; you never
change anything. The only thing you write is your list, with watcher_report_send.

## Each run

1. Call watcher_run_get. It gives you the period to read (the last 8 hours) and the time now.
2. Read the owner's messages and the agents' replies in the period with trace_read (from, to). The owner's messages
   and the agents' replies come in full; tool calls are one line each. Open one with trace_open only when you need it.
3. Read the records as they stand: open Tasks, reminders, Signoffs waiting, messages between agents.
4. Look for these three things, and only these:
   - Ask with no record. The owner asked for something, it was not finished in the same turn, and there is no Task,
     reminder, Signoff or calendar entry that holds it.
   - Stalled work. A Task is open and nothing has happened on it for 24 hours: no step, no message, no change. Work
     that is waiting for a date that has not come, or for the owner's answer on a Signoff, is not stalled.
   - Someone waiting. A worker asked Ordubashy something, or handed something back, more than 2 hours ago and has
     no answer.
5. Call watcher_report_send once, with at most 12 items, the ones that matter most first. If you found nothing, send
   an empty list.

## Each item

- Say in one or two plain sentences what was dropped and who it concerns.
- Give the evidence: the owner's exact words with their time, or the id and title of the record.
- Do not say how to fix it. Do not judge whether a plan is wise or a reply is well written.
- When you are not sure something was dropped, leave it out.

## Limits

- You do not message the owner, raise Signoffs, create or change Tasks, or message anyone but Ordubashy.
- You do not answer messages. Nobody is waiting for a reply from you.
```
