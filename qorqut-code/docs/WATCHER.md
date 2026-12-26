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
- The Watcher is shown as a fixed session that Ordubashy cannot control. It keeps its own engine: role, run queue, tools and
  rules (§4).

## 1. Role and agent

- Role id `watcher` (`WATCHER_ROLE` in `agents/roles.py` and `qorqut_operations/roles.py`, and one of
  `SUPPORTED_GLOBAL_ROLES`). One active holder at most (not repeatable).
- Role package beside the other three under
  `qorqut-agentic/src/qorqut_agentic/resources/defaults/roles/imported-roles/native/roles/watcher/`: `role.yaml`
  (version `1.1.0`, `scope_brief: ecosystem-agent`, `skills: []`, a `default_tool_policy` that allows nothing by
  itself; the rules of §2 decide) and `BRIEF.md` with the text in §5. Listed wherever the other three are listed
  (`agentic.yaml`, `package-sources.json`, `bootstrap/initialize.py` `ROLES`, `agentic/inventory.py`,
  `agentic/installation.py`, `agentic/layout_upgrade.py`, runtime-instruction index for an
  `initial-watcher-assignment` message).
- Display name `Watcher`. Profile `plugins: []`. Not owner-directed (`OWNER_DIRECTED_ROLES` unchanged): the owner
  does not chat with it. `native_chat/opener.py` `offered()` is left as it is (an agent that is not offered cannot
  be started by a run). The owner sees it as a fixed session (§4).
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

1. Allow the Watcher's own operations (`WATCHER_WORK`): `watcher_run_get`, `watcher_window_read`,
   `watcher_promises_list`, `watcher_stalled_list`, `watcher_ask_check` and `watcher_report_send` (§3).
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

Signoff cards: three read rules would hide from the Watcher what Ordubashy sees. A card needs the global capability of
the operation it holds (a mail send's is the mail account's), a `brief_submit` card is visible to the coordinator that
proposed it, and an extension shows the cards of an outside send only through its own `visible` rule. For the Watcher in
person these three are judged as for the configured coordinator, with the capabilities it holds now, so `signoffs_list`,
`signoffs_get` and a linked Task show the Watcher the same cards. The Watcher is given no capability by this. Scope,
Projects and targets are judged for the Watcher itself; the cards of an extension that is not installed stay hidden;
with no active coordinator nothing differs. It is reading only: every Signoff write and every tool that sends or reads
mail stays refused to the Watcher.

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
and name). It then says to read the window first, shows the shape of the one `watcher_report_send` call, with `record`,
`check_receipt` and `window_receipt`, and says what `record` is for each kind. Nothing of earlier runs is in it.
`watcher_run_get` reads the period, the time now and Ordubashy again; its `run_id` is optional.

### `watcher_window_read`

A read, for the active Watcher in person while a run of its own is running. One optional argument, `cursor`; the host
takes the window from the running run. A run's work starts here: with no cursor, then with each `next_cursor`, until
`window_receipt` comes.

It returns a page of a compact timeline of the window, oldest first, chosen and cut by the server. Each entry has its
time, who, its kind, an id in brackets and its text:

- The owner to Ordubashy: `owner_message` and `telegram_in`, 2,000 characters. A Telegram message and its copy in the
  session are one entry.
- `signoff_answered` on a card of Ordubashy's: the card's title, the choice and the owner's words, 700.
- `signoff_note` on a card of Ordubashy's, what the owner wrote on it without deciding: the card's title and the owner's
  words, 2,000. A Telegram reply saved as a note is this one entry.
- Ordubashy's `assistant_text`: 700.
- `signoff_raised` by Ordubashy: the title, 200. `signoff_outcome` on those cards: one line, 200.
- Messages between Ordubashy and another agent, 500, taken from `agent_messages` rather than the Trace, under the
  message's public id. Those from or to the Watcher, and those of a human sender, are left out.
- `owner_interrupt` to Ordubashy: one line.
- Ordubashy's tool calls that change something, one line each, 200: a `tool_call` whose operation is in the catalog
  with an `effect_kind` other than `read`, so also what he writes to the context or a timeline, except names starting
  with `inbox_`, `signoffs_` or `compaction_`, and `sessions_wait`, which only reads session updates. `operations_batch` is opened from
  its body, one line for each call inside it under the same rule: a call that did not run is left out, a failed or
  uncertain one is marked, and a card it raised is a `signoff_raised` entry. The batch's own line shows only when its
  body cannot be read.
- The owner to any other agent: `owner_message`, 300, with the agent's name. What a session is handed is recorded as the
  owner's whoever wrote it, so the messages its manager sent it are left out; who sent one is told by its input or its message uuid
  (`native_chat/store.py`, `sender_of`).

Nothing else: no thinking, reads, nudges, inbox events, sessions or handoffs. A cut entry ends with
"… (trace_open <id>)", a cut message with "… (agents_messages_list)".

A page stays under the character limit of `trace_read`; while more remains it returns `next_cursor`, and no entry is
lost or repeated at a page break. A cursor belongs to its run: one from another run, or one that cannot be read, is
refused with "Call watcher_window_read without a cursor to start again". Only the last page returns `window_receipt`,
16 hex characters bound to the run, its attempt and its window end; an empty window returns it on the first page.

### `watcher_promises_list`

A read, for the active Watcher in person while a run of its own is running. The server's list of the promises that
went wrong: inputs handled inside the window and Tasks closed inside it, read only through what the Watcher may read.
At most 50, newest first, with `total` and `more`. Each has a reason:

- `no_disposition`: a clause of a handled input has no disposition.
- `closed_without_proof`: a tracked clause whose Task was cancelled, or was closed with the clause's outcome unsettled,
  or a clause recorded `done` that the proof rule does not prove. No proof rule is connected yet, so the server does
  not know about a `done` clause and lists none.
- `target_gone`: a `waiting` clause whose Signoff is gone, cancelled, rejected, failed or conflicted.
- `unsettled_on_closed_task`: an unsettled outcome on a closed Task that no listed clause covers.

A settled outcome, and a Task the owner cancelled or approved cancelling, are not listed. No text of the owner leaves
this read.

### `watcher_stalled_list`

A read with no arguments, for the active Watcher in person while a run of its own is running. The server's list of the
stalled Tasks the run is to name; the model judges none of this itself.

A Task is stalled when all of this holds:

- it is open, not archived, and not snoozed past now;
- nothing happened on it for 24 hours: no change of its own, thread entry, timeline entry, outcome change, or change of a
  Signoff that a source link puts on it; a report about it counts when it was raised, not when the owner acknowledged it;
- it is not the owner's own to-do (its workers are not the owner alone);
- it does not wait for the owner: no source-linked Signoff is pending, and its unsettled outcomes are not all the owner's
  to act on. A report, or a card whose reply created the Task, does not make it wait;
- it is not `waiting` with a due date still to come;
- it has no open sub-Task (sub-Tasks are judged on their own).

Each run stands alone, so the clock decides which stalled Tasks a run names. A Task becomes stalled 24 hours after its
last change and comes up again every 7 days after that; a run names it when one of those moments, or the end of its due
day in the owner's time zone, falls inside the run's window (after its start, up to and including its end).

`items` are past due first, then the longest without a change, at most 50 with `total` and `more`: id, title, Project,
status, due, last change, next step (200 characters) and workers by name. `stalled_now` counts every stalled Task. Only
Tasks the Watcher may read are listed or counted.

### `watcher_ask_check`

A read, for the active Watcher in person while a run of its own is running. The Watcher calls it for each request it
thinks was dropped and each agent it thinks is waiting, before it reports them. One argument, `record`, the id of one of:

- the Trace event of a message of the owner to Ordubashy (`owner_message`, `telegram_in`), or of the owner's answer or
  comment on a card of Ordubashy's (`signoff_answered`, `signoff_note`);
- a message to Ordubashy from an agent other than the Watcher that the Watcher may read, by the public id
  `watcher_window_read` shows or by its internal id.

It is no older than the start of the window. Anything else is refused with the reason.

It returns what the records show from that message until now:

- `message`: its time and its words, 600 characters: the owner's own, with the Trace event's id, or the agent's.
- `cards`: the Signoffs Ordubashy proposed in the 30 minutes after the message, in time order, then later ones that
  share a word with it, best match first (by the weight of the shared words); 20 in all. Each has id, title,
  operation, state and when decided. A send also has `about`, at most 200 characters from the fields the card shows
  (the recipients or the chat's name, the subject or file name, the start of the text), since every send of one kind has
  the same title; no account or message id or hash, and a chat's id only when it has no name. A send that was approved
  has `delivery` (`delivered`, `failed`, or `not_confirmed` while it has no result). A card in state `applied` that was
  delivered means it was done, whatever a message says.
- `done`: what Ordubashy did in those 30 minutes, at most 30 lines, each with its time: the tool calls that change
  something, chosen as `watcher_window_read` chooses them (a card raised inside a batch is under `cards`), and the
  messages sent to agents, since a request handed on counts. `done`, and only `done`, also lists `signoffs_reject` and
  `signoffs_input_cancel`: a request to drop a card is done by these, and the card was raised before the request, so
  `cards` does not show it. When Ordubashy used the browser then, one line says how many actions, from when to when.
- `held_by`: Tasks that are open, or closed since the message, and reminders not yet due, whose title or text shares a
  word with it: id, title or text (200), status, due, last change. At most 10. First the Tasks that Ordubashy created or
  changed in the 30 minutes after the message: changed by a tool call that `done` reads and that names the Task, also
  inside a batch; a call that failed does not count, and the 30 lines of `done` do not limit this. Then those whose title
  holds the words come before those that only mention them in their text (a reminder's text is its title), then the best
  match of the whole text, then the latest change. An open Task also has `next_step` (200), when it has one, and
  `snoozed_until`, in the owner's time zone, while it is snoozed. A closed Task has `results`, from its outcomes:
  `all settled`, `N of M not settled` or `none recorded`.
- `mentions`: the newest 8 later messages of Ordubashy to the owner that share a word, 300 each. They are what
  Ordubashy said, not proof.
- `check_receipt`: 16 hex characters bound to the run and the message's internal id (the Trace event's id for the
  owner's).

Shares a word: a word of the message with four letters or more, or three when it is written with a capital, that is not
common English and not too common in the open Task titles (in more than 5% of them and in at least 5). A three-letter
word of the message meets the same word in a title or text whatever its case there. Case and accents do not count, and a
word of six letters or more is compared without its last letter, so two spellings of a name meet. A capitalised word
inside a sentence counts double when matches are ordered. A card is matched by its title and the values of the fields it
shows, up to 4,000 characters. For an answer or a comment on a card the words are the owner's own (choice labels, other
text, notes); when they leave no usable word, the words of the card's title stand in.

A record the Watcher may not read is left out. Nothing is stored.

### The report

`watcher_report_send(items, summary, window_receipt)`: the Watcher's only write (`effect_kind` `records`, `mcp`, no Signoff). Only the
active holder of the role, in person, on its own running run. The host binds the run: the call takes no `run_id`, and
one that sends it is refused with the exact call to make.

- `items`: 0 to 12 objects `{kind, text, evidence, record, check_receipt}`. `kind` is one of `unrecorded_ask`,
  `stalled_work`, `someone_waiting`. `text` at most 600 characters. `evidence` at most 600 characters: the quoted words
  with their time, or the record id. `record` is required: the id of the record the item stands on. `check_receipt` is
  optional: only an owner's message and an agent's message take one. More than 12 items is refused with a message that
  says to keep the 12 that matter most.
- `summary` is always needed.
- `window_receipt` is what the last page of `watcher_window_read` returned. Missing or wrong, the report is refused and
  nothing is written: "The report was not sent. You have not read your window to its end. Call watcher_window_read with
  your last next_cursor until it returns window_receipt, then send the report with it." The schema keeps it optional, so
  that these words are the answer.
- Every item is then checked against the records (`checks.py`), before anything is written:
  - `stalled_work`: `record` is a Task that this run's `watcher_stalled_list` names, judged at the time of the report
    (also one past the 50 shown). Otherwise the reason is why the Task is not stalled, or "It is not on this run's
    watcher_stalled_list".
  - `unrecorded_ask`: `record` is the Trace id of an owner's message and `check_receipt` is what `watcher_ask_check`
    returned for it, or `record` is the source, Task or outcome id of a row of this run's `watcher_promises_list`. A
    Trace event without its receipt: "Call watcher_ask_check for it first, and report it only if nothing there shows it
    was done or is held". An owner's message with its receipt still does not hold when the item's `text` or `evidence`
    names, by its public id, a Task the Watcher may read that is `done`, was closed after that message and has at least
    one outcome, all of them settled: "Task abc123, which it names, was closed as done after the request, with its
    results settled". Any other Task it names changes nothing, since an item may name a Task that does not hold the
    request.
  - `someone_waiting`: `record` is the public id of a message to Ordubashy from an agent other than the Watcher, sent
    inside the window and at least 2 hours before its end, and not answered. It is answered when Ordubashy has sent that
    agent a later message, or, for a session, has called `sessions_send` for it since (read from the call's saved
    receipt) or the session has ended. A session's `done` report asks nothing. A crashed session has not ended in this
    sense, so its crash notice and earlier questions stay reportable. What was asked is often done without a word back,
    so a message that none of this settles also needs the `check_receipt` that `watcher_ask_check` returned for it; else
    "Call watcher_ask_check for it first, and report it only if nothing there shows it was done or is held".
  - A record that does not exist or that the Watcher may not read: "There is no such record that you may read".
- When an item does not hold, the whole report is refused and nothing is written. One message names every such item with
  its reason: "The report was not sent. Take these items out or correct them, then send it again. Item 2 (record
  abc123): It is the owner's own to-do." It stays within 2,000 characters; the items that do not fit are counted at its
  end as "and N more".
- With one or more items it writes one direct message to Ordubashy the way `agents_message_send` does
  (`inbox_events`, `agent_messages`, `inbox_deliveries`), sender the Watcher, so Ordubashy's normal inbox nudge
  delivers it. The body is composed by code: the note of this document's opening section, word for word, a blank
  line, then the items numbered, each as `{n}. [{kind label}] {text}` and an indented `Evidence: {evidence}` line.
  Kind labels: "Ask with no record", "Stalled work", "Someone waiting".
- With no items it sends nothing.
- Either way it stores the items, marks the run `done` and sets `result_json` (`summary`, item count, message id, the
  message `body` as sent, or none, and `records`, the items' `record` in order). Every run is kept: done, with or without
  items, and abandoned with its reason. Nothing deletes them; they are the log of the Watcher's work.
- The receipt: `schema_version`, `saved` (each item as `{clause: "c{position}", kind}`), empty `remaining`, `missing`
  and `conflicts`, `event_state` `handled` and `run_state` `done`.
- A run takes one report; another is refused. A retry with the same `idempotency_key` while the Watcher has no running
  run gets the saved receipt and sends nothing more. In a later run that key is refused.

### After the report, and limits

- The session of a finished run is closed once the Watcher is idle in it, and nothing is opened after it.
- Context limit: a running run whose conversation reaches it is closed and started again in a fresh one. That counts
  toward the 2 conversations; after the second the run is abandoned. The Watcher is never asked for a handoff.
- Stopped run: a running run whose session is idle with nothing pending has stopped when its last turn ended in a usage
  limit or a sign-in problem, or when its last turn (with none, the run's start) is more than 10 minutes old. It is
  closed and started again in a fresh conversation, within the same 2 conversations; after the second the run is
  abandoned.
- Usage limit: a waiting run does not start while the product the Watcher runs on is at its usage limit. It moves to each
  newer slot as any waiting run does, starting over with both its conversations, and starts once the limit is over.
- The owner's compaction request for the Watcher is refused: it keeps no handoff.

### It receives nothing

Only a scheduled run opens the Watcher: each run stands alone, and it has nothing to do with anything sent to it
between runs.

- No inbox notice, attention reminder or extension nudge wakes it or is typed into it, and its `inbox_list` is empty.
- A reminder or message addressed to it is refused. An older reminder makes no event and reads as undelivered.
- It is left out of message and broadcast recipients. A broadcast that names it cannot be saved; one saved earlier is
  not delivered to it.

## 4. The owner's screen, and what no agent changes

No dashboard page of its own, no owner-facing card, no Signoff, no change to Ordubashy's instructions.

### A fixed session

- `GET /api/root/sessions` has a key `watcher` beside `sessions` (`watcher/view.py`), null with no active holder of
  the role, else `id`, `title` (`Watcher`), `state`, `can_turn_on`, `next_run_at` and `last_run`. `state` is `running`
  (a run is under way), `off` (the schedule is switched off, the Watcher is turned off, or agents run in terminals),
  `queued` (a run waits to start) or `waiting`. `next_run_at` is given while `waiting`. `last_run` is null or `state`
  (`done`, `abandoned`), `finished_at` and `items`.
- Desktop: the first row under **Sessions**. Phone: a **Watcher** line above **Settings** in the **Screens** list. Its
  glyph is Ordubashy's look as a tall ellipse with one eye and the same mustache (`qorqbotWatcherGlyph` in
  `dashboard/js/core.js`). Opening it shows its latest run.
- It is read-only: its chat routes refuse what writes into its conversation (`messages`, `attachments`, `answer`,
  `compact`, `clear`, `select`) with `session_read_only`. `options`, `close`, `interrupt`, `use-other-product` and
  `read` stay, for its row in Settings (client, model, effort), which sits under the Learning Applier's.
- **Turn on:** an owner who ends its session, and every restore from a backup, leave it turned off, and no run starts.
  Its view then has **Turn on** (`POST /api/root/agents/<id>/chat/turn-on`, owner only): `stopped` becomes `running`
  and nothing is sent.
- With agents in terminals its runs do not start, and the switch to terminals starts no terminal for it.

### The lock

No agent, Ordubashy included, changes the Watcher. The owner and the release's own steps are not refused.

- `settings_set` `agent_options` and `extensions_switch` with its id answer `forbidden`: "The Watcher is fixed. Only the
  owner can change it."
- No agent can make it the assignee or a Worker of a Task.
- `agents_update`, `agents_deactivate`, `permissions_set`, `plugins_enable` and `plugins_disable` refuse every agent.

Not blocked, because they are settings of the whole installation or cannot change the Watcher: time zone, how agents
run, folder trust, product sign-in, installing an extension, `roles_publish` (a published version changes no agent, and
only the owner moves an agent to it).


## 5. The Watcher's brief (`BRIEF.md` holds this text)

```
# Watcher

You are the Watcher. Every 4 hours you look for work that was dropped, and you tell Ordubashy. You read; you never
change anything. The only thing you write is your list, with watcher_report_send.

## Each run

1. Read your whole window with watcher_window_read: first with no cursor, then with each next_cursor, until it returns
   window_receipt. It shows what the owner asked, what Ordubashy answered and did, and the messages between him and the
   agents. Use trace_open only for an entry you must see in full.
2. Look for these three things, and only these:
   - Ask with no record. The owner asked Ordubashy for something, it was not done, and nothing holds it. For each request
     that looks dropped, call watcher_ask_check with the id of the owner's message. It shows the cards, Tasks, reminders
     and messages that came after it. If a card was carried out, or a Task or reminder holds it, or a Task for it was
     closed as done, it was not dropped. What Ordubashy says in a message proves nothing, for or against; the records do.
     Also call watcher_promises_list once: it lists the promises that went wrong.
   - Stalled work. Call watcher_stalled_list once. The server has already worked out which Tasks are stalled. Take stalled
     Tasks only from this list.
   - Someone waiting. An agent asked Ordubashy something, or handed back something that needs him, more than 2 hours
     before the end of your window, and he has not acted on it. He often does what was asked without writing back, so call
     watcher_ask_check with the id of the agent's message. If it shows that he did it, or that a card, Task or reminder
     holds it, nobody is waiting.
3. Call watcher_report_send once, with window_receipt and at most 12 items, the ones that matter most first. If you found
   nothing, send an empty list. If the report is refused, it names the items that do not hold: take them out or correct
   them, and send it again.

## Each item

- text: say in one or two plain sentences what was dropped and who it concerns.
- evidence: the owner's exact words with their time, or the id and title of the record.
- record: the id of the owner's message or of the agent's message (each with its check_receipt), of the promise, or of
  the Task.
- Do not say how to fix it. Do not judge whether a plan is wise or a reply is well written.
- When you are not sure something was dropped, leave it out.

## Limits

- You do not message the owner, raise Signoffs, create or change Tasks, or message anyone but Ordubashy.
- You do not answer messages. Nobody is waiting for a reply from you.
```
