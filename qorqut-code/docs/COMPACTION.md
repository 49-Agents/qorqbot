# Compaction of an agent's conversation

When an agent's conversation fills up, Qorqbot does not let the client
summarise it. The agent files a handoff, the conversation is closed, and a fresh
one starts from the agent's instructions, the owner's own messages to it and that
handoff.

This covers every agent, Ordubashy and the workers alike, on Claude Code and on
Codex.

The owner can also ask for a handoff at any time with `/compact`; the request
uses this same flow even when the context is small. `/clear` instead starts a
fresh conversation without a handoff.

Paths are relative to `qorqut-code/app/qorqut/` unless they say otherwise.

## What is carried over, and what is not

| Kind of context | What happens to it |
|---|---|
| Instructions (role, rules, plugins) | Not carried. The fresh session's start file (`AGENTS.md`) loads them again. |
| Skills and tool results read along the way | Not carried. The agent reads them again if it needs them. |
| Operational state (Tasks, Signoffs, Actions) | Not copied. The handoff names the Task that holds each piece of work. |
| The owner's messages | Quoted in their exact words from the records, each with a status the agent gave it. An agent gets the messages the owner sent to it; Ordubashy also gets the private owner threads. |
| Where the agent stopped | Two or three lines the agent writes, plus the last messages word for word. |
| Who holds which work | Ordubashy only: one paragraph he writes, plus the open Tasks each worker holds, from the records. |
| The startup briefing (startup inventory, team current work, management intake) | Carried in the opening, composed when the opening is composed, in its own `<qorqut-startup-briefing>` block after the `<qorqut-handoff>` block. When it cannot be composed, is empty, or is longer than 80,000 characters, the block holds a fixed pointer text instead. |

A wake that resumes an existing conversation carries no startup briefing (the
inbox already delivers each new event). Only a new conversation carries the
briefing block (whether opened by a wake when no conversation existed or with
`new_conversation`, or by Qorqut's opening). An owner Chat message opens the
session as itself and carries no briefing.

No model writes a summary of the conversation.

The owner's messages are quoted in their exact words. In the opening of Ordubashy
and of the Learning Applier (`learning-applier`) each one is cut at 3,000 characters (`MESSAGE_CAP`), and both sections of them
(listed, and arrived while filing), headings included, take at most 120,000
characters (`OWNER_SECTION_CAP`). The newest are kept whole back to one point in
time. Every older one is a line: time, ID, filed status and Task IDs, and with
no more than one Task the next step, cut to 80 characters. The section says once
that such a message is read in full with `conversation_history_get`. Half of the
cap (`OWNER_WHOLE_ROOM`, 60,000 characters) is kept for the newest messages in
their exact words. If the lines do not fit beside them, the oldest fold into one
line with their count, their first
and last time, how many are still open (`partly`, `remaining` or no status,
which includes all that arrived while filing) and the
`conversation_history_search` call with the `since` and `until` that reads them.
A worker may not search, so its line gives the IDs of the still-open ones
instead, to read with `conversation_history_get`; closed ones are only counted.
So nothing is lost: every message is listed, or counted with a way to read it.
Folding changes the opening's text only: the filing and the messages with no
status stay complete, so an open message that was folded is listed again in the
next handoff.

A worker may call `conversation_history_get` for the messages it got in its own
chat and for nothing else: any other ID is refused, whether it exists or not. It
gets the message alone (ID, time, channel, text), without what followed it. The
Watcher may not call it. An agent that may not gets every message whole, except
in the opening that ends a block (see "Blocked").

The form and the opening list at most the newest 100 owner messages per channel
and period (`MAX_MESSAGES`); an older message still left open from the last
handoff is listed as well. When the opening leaves any out, one line says how
many, per channel (chat, thread), and the times of the first and last, for the
listed period and for the messages that arrived while filing. They are counted
in the database and their text is not loaded. For Ordubashy the line also gives
the `since` and `until` that `conversation_history_search` reads them with; that
read is not limited to the unlisted messages' channel, so it can return other
owner messages of the same time, and a long result is read with `next_cursor`.
A worker may not call the search, so its line has the count and times only. With
nothing left out there is no line.

## When

`native_chat/compaction.py` asks for the handoff when the context holds
`limit()` tokens: 520,000 (`ORDUBASHY_LIMIT_TOKENS`) for Ordubashy and 400,000
(`LIMIT_TOKENS`) for every other agent and session. A model whose own window is small
gets less: 70% of that window, or 45,000 tokens before its end, whichever
comes first.

Nothing is sent before that limit. A "wrap up, start no new long work" notice
would do harm: agents read one as a reason to put off owner requests until the
handoff, and an agent that stops working stops filling its context, so the
handoff itself comes much later.

It also asks when the last turn failed because the context is full (the host's
`last_turn` is labelled `context_full`; `account_errors.label_of` also reads the
client's sentence from a host that started before the label existed). This needs
no context size: it applies with no reading, a reading below the limit or an
unknown window. The row's `reason` stays `context`, and `request_json` holds
`cause: context_full`. The flow is the same, so a request that fails on the same
error is sent twice at most and the conversation is then replaced without a
filing. A later turn that completes replaces `last_turn`, so the older error
starts nothing, and the fresh conversation has a host of its own, which does not
hold the closed one's error.

The context size comes from the client. The Claude driver reads the `usage` of
every model request of the session itself (not of a subagent) and reports it in
a `usage` event each time it has moved by 10,000 tokens, and again when a turn
ends. The host keeps the last reading in `status.usage`
(`{tokens, window, at}`). A session whose client reports nothing is compacted
only after a full-context error or on the owner's request.

## Blocked: the input is too large for the context

A conversation that is too large fails every turn, so recovery is tried
**2** times at most:

1. The first hard context error starts one recovery (see "When").
2. If the fresh conversation also ends a turn on a hard context error before any
   turn of it completes, the agent is **blocked**.

One completed turn resets the count. The count and the block are kept in the
`compactions` row that names the fresh conversation (`request_json.cause` and
`opened_json`), so a service restart keeps them.

While blocked:

- the failed session is closed (the agent stays on);
- no wake, inbox notice or reminder opens the agent (`SessionOpener.wake` and
  `wakeable`). Pending items stay pending: none is dropped or acknowledged;
- the agent's Chat shows, where a turn error shows: "This agent is stopped: its input is too large for
  its context. Start a new conversation or send a shorter message." No input is
  named, because nothing records which one did not fit;
- Ordubashy gets one `context_blocked` inbox event per block (its repair text: stop a session and start a new one with a
  brief that carries the work forward; the Watcher and the Learning Applier start fresh on their next run). When Ordubashy is the blocked agent, the
  Chat line is the owner's notice and nothing else is sent.

Only these end a block, and each allows **one** fresh attempt. If the attempt
also fails on the error before a completed turn, the agent is blocked again at
once.

| Exit | The fresh conversation |
|---|---|
| A new owner message in Chat, a file upload or Telegram | The bounded opening; the message follows it, once. |
| A comment, private message or Signoff answer the owner wrote to the agent after the block | The bounded opening; the item stays an ordinary inbox item. Told from the event's stored author and time, so an agent's relay does not count, and one item gives one attempt. |
| The owner's `/compact` | The bounded opening, with the note given with it. No handoff is asked for. |
| Ordubashy's forced wake of the agent (a session he restarts) | The bounded opening. |
| The owner's `/clear` or New conversation | The one they start at any other time. |

The bounded opening is the opening of a recovery whose `cause` is `block_exit`.
It never resumes the failed conversation, and it has both limits on the owner's
messages for every agent (`MESSAGE_CAP`, `OWNER_SECTION_CAP`). An agent that may
not read messages by ID is named no tool: a cut message gives its length and id,
a shortened one is its line, and the folded and unlisted ones are counted with
their period. A private thread comment that ends Ordubashy's block is quoted in
the opening, and its inbox item stays pending until he handles it. The block is
released when the fresh conversation has the opening, so an attempt that never
starts leaves the agent blocked. A New conversation after such an attempt closes
the row it left waiting and lists its open messages again.

## The flow

The controller's `step` runs on every pass of the native Chat backend. It never
waits. Every agent with a running session has a flow of its own, and one agent's
flow, failure or timeout never touches another's. One row of `compactions` per
agent is its whole durable state.

An agent with a flow is read on every pass. The agents with a running session and
no flow are looked at once every 5 seconds (`CHECK_SECONDS`): the state folders
list the running sessions, and each one is asked for its state. A session that is
not running is never read, started or woken.

1. **Ask.** `CompactionHandoff.ask` creates the row and fixes the list of owner
   messages the handoff answers for. The request goes to the host as a plain
   message, also while a turn is running; the agent then gets it when its
   current tool call ends.
2. **File.** The agent files any rule the owner stated on how agents work
   (`experience_observation_file`), then calls `compaction_handoff_file` once, from
   memory. The call is refused as a whole, with every reason, if a listed
   message has no status, or Ordubashy's `partly` or `remaining` message names no
   Task. Another agent may name none for those statuses, and a Task the agent may
   not write on is a reason in that list, not a bare denial.
3. **Stop.** The filing ends the turn. In Claude Code the activity hook answers
   `continue: false` to the filing that closes this conversation
   (`closes_conversation` in its result), so the client makes no further
   request; its Stop hooks do not run on such a turn. Codex has no such stop:
   its agent is asked to stop by itself. A filing nobody asked for closes
   nothing, and its turn goes on. The controller waits for the turn of the
   request to end, not for a later one that another input started. A turn that
   goes on for two minutes is interrupted. A conversation that has gone is
   replaced at once: nothing is waited for and nothing is stopped.
4. **Replace.** `SessionOpener.replace` closes the host and starts a fresh
   conversation whose first message is the opening. Both happen under the agent's one open at a time, so no other input
   can open the agent in between and resume the closed conversation; while the
   replacement runs, an ordinary open is refused with `session_starting`
   (`SessionOpener._compaction_replacing`). The opening is written after the
   close, so an owner message that reached the closing conversation is in it.
5. **Record.** The row gets `opened_at` and the ids of the closed and the fresh
   conversation.

The replacement is not an input source. It never opens an agent the owner
turned off, never turns one on or off, and a failure is neither paced nor
counted as an open failure. It closes only the conversation it was
asked to replace. If the fresh conversation cannot be started, the agent is
left asleep with the closed conversation still selected, the controller tries
twice more, and after that the next input resumes the closed conversation and
the flow continues from its row.

If the turn ends without a filing, the request is sent once more in a turn of
its own. If that turn also ends without one, or nothing is filed within 15
minutes, the conversation is replaced anyway. The opening then says no handoff
was filed and gives every message without a status.

The notice, request and opening start with tags (`<qorqut-handoff-notice>`,
`<qorqut-handoff-request>`, `<qorqut-handoff>`), and the opening ends with the
startup briefing's own `<qorqut-startup-briefing>` block, so Chat does not show
them as the owner's words and the owner-turn index never holds them. Assistant text
after the request is hidden until the next visible owner message, and produces
no reply completion or unread notification. Tool calls are projected as usual.

If the service restarts, the session closes or the owner ends it, the flow in
memory is dropped. It continues from its row when the same conversation runs
again. A filed handoff keeps its flow without a host: the replacement is owed
whether or not a session runs, and a waiting input must find the fresh
conversation rather than the one that filed. A request is never sent to another
conversation.

A restart does not start the limits again. The row's `request_json` holds the
time of the first ask (`first_asked_at`; `requested_at` is the latest ask), when
the host took the current ask (`accepted_at`), when stopping began
(`stopping_at`) and how many times an opening was started (`tries`, counted as
each attempt starts). A flow picked up from its row counts the 15 minutes, the
stop and close waits and the three opening attempts from these, so a limit that
ran out while the service was down is acted on at the next pass. A wall clock
that moved back counts as no time passed. Giving up on the attempts pauses the
opening and clears the count and `stopping_at`, so a later retry has three
attempts and a stop wait of its own; a restart alone does not re-arm a paused
opening (see "A paused or expired opening"). An owner request that moves to another conversation keeps only
the first-ask time. A context row left over from an earlier conversation gets a
new first-ask time when it is asked again. A row without these fields takes
`requested_at` as the first ask and starts its limits at the pick-up.

## A paused or expired opening

The staged opening is a marker file in the agent's workspace
(`.qorqut/compaction-opening.json`). While it waits, ordinary opens of the agent
are refused. A paused marker stores when it was paused (`paused_at`) and whether
its one automatic re-arm was used (`auto_rearmed`); both survive a restart. A
paused marker with no pause time starts its wait when the controller first sees
it.

- **Certainly not delivered** (no `received`): 30 minutes after the pause the
  controller re-arms it once, with the usual three attempts. If those fail it is
  paused again, and from then on only the owner re-arms it. An agent that is off
  or paused, or not offered, is not re-armed.
- **Delivery uncertain** (`received`, not `published`): never sent again
  automatically. It is recorded as opened if the running conversation's
  transcript shows it. The wait ends early when that conversation is itself full:
  the handoff expires at once, filed or not, as described below. At the handoff
  limit the conversation is then asked for a handoff as any other. A hard context
  error there is the recovery's second attempt, so the agent is blocked at once.

A **filed** handoff that was asked for and is still unopened 24 hours after the
first ask (`first_asked_at`) expires. The row is closed with `opened_at`, no
`closed` or `session` id, so Chat shows no marker, and `expired` in
`opened_json`. Listed messages with no status go to `unanswered`, so the next
handoff lists them again, as it does the `partly` and `remaining` ones. Task
notes stay. The staged marker is removed, so ordinary opens work again. Nothing
expires while a flow for the agent is in progress, or while a received opening
is still being confirmed. A handoff the agent filed unasked was never asked for
and does not expire.

## The filing

`compaction_handoff_get` returns the form: the listed messages with handles
`m1`, `m2`, and what the previous handoff left open. `compaction_handoff_file`
takes:

- `messages`: one entry per listed message with `status` (`done`, `partly`,
  `remaining` or `on_tasks`) and a `note` on what was done so far. Use `on_tasks`
  once every part still open is held by an open Task: give `parts` (one to eight
  entries, each with `task_id`, `part` saying what it holds, and optional
  `next_step`) instead of `task_id` and `next_step` on the message. Each Task
  must be open, unarchived and writable by the filer. Use `partly` or `remaining`
  for a message the agent must come back to itself: a part with no Task yet, or
  an answer still owed to the owner. For those statuses, give the `task_id` that
  holds the work and an optional `next_step`. Ordubashy must name the Task. Any
  other agent leaves `task_id` out when no Task holds the work; the opening then
  shows the status and note without a Task to read.
- `tasks`: notes for Tasks that no owner message is tied to.
- `stopped`: the step in progress, the last action and its result, the next
  action, and what is being waited on.
- `workers`: who was assigned what. Ordubashy must give it; any other agent may
  leave it out, and the opening then has no section for it.
- `not_recorded`: anything that sits on no record.

Filing is what records it. Changed notes are written onto the Task as a comment,
and a next step is set there, through the Task engine's own operations. An
entry unchanged since the last opened handoff writes nothing on its Task, while
remaining in the filing and the opening. Entries may repeat the same note and
next step with whitespace differences, or start their note with `Unchanged` and
leave the next step absent or equal; an owner's message must also keep its
status for the latter form. A part of an `on_tasks` entry always writes. Where
every entry for a Task is unchanged, the result says nothing was written. The
stopped and also-open notes still write.
Handoff notes keep the thread entry and Task change, but create no inbox events.
The owner's words are never copied into a Task note. An agent whose
role may not write on Tasks (the Learning Applier) can name none: its filing
says what matters in the notes.

Both tools are for an agent in person, and each agent reads and files only its
own handoff. A delegated identity and the owner are refused.

A message that is `partly` or `remaining` is listed again in the next handoff
until one marks it `done` or `on_tasks`. An `on_tasks` message is shown once
more in the opening, with each part and its Task, and is not listed after that.

## The log

`compactions` has one row per compaction: why and when it was asked for
(`reason`: `context` or `owner`; clear rows use `clear`), `requested_at`,
`request_json` with the context size or the owner's note and conversation, the
period it answers for, the filing (`filing_json`), and when the next conversation
was opened from it (`opened_at`, and the messages that got no status in
`opened_json`). `opened_json` also holds the id of the conversation that was
closed (`closed`) and the id of the fresh one (`session`). It holds message ids,
not the owner's text, and it is excluded from the general operational history.

## Asked for by the owner: `/compact`

The owner can compact a conversation from the composer at any context size. The
agent gets the usual handoff request; any note after `/compact` is included in
that request. The existing ask, file, stop, replace and record stages apply. If
the agent cannot file, it is asked once more and then replaced without a filing;
an old unfiled request with no flow is abandoned after 30 minutes so it cannot
block `/clear`. A staged request follows the conversation that is running when
the controller next sees the agent.

## Asked for by the owner: `/clear`

`/clear` closes the current conversation and starts a fresh one with the agent's
instructions and one notice. It does not file or carry over a handoff. The
`clear` row records the old and new conversation ids, so Chat shows the earlier
conversation above a “Conversation cleared” marker. Repeating the same
idempotency key returns the first result without clearing again. Terminals mode
keeps the client's own `/clear` behavior.

## In Chat

A conversation that a context or owner compaction opened has a "Context
compacted" marker at its top; a clear has a "Conversation cleared" marker. The
conversation before it stays on screen above the marker, so the owner reads
across the lineage as one chat. When the compaction happens while
Chat is open, what was on screen stays where it is and the fresh conversation
follows below it. When Chat is opened on a fresh conversation that is still
shorter than a page, the newest page of the one before is brought in at once.
"Load older messages" (scrolling up) goes on into earlier pages and earlier
conversations. The notice, request, opening and the assistant's handoff turn
stay hidden.

The fresh conversation is selected a moment before its row records the link
(`opened`), so Chat keeps the conversation on screen above a fresh one that
names no predecessor yet. When the link names it, the marker appears; when it
names another conversation, or none arrives within a minute (a conversation no
compaction opened), Chat drops it once the reader is at the bottom.

The Chat state names the earlier conversation in `conversation.continues`
(`docs/v1.2/NATIVE_CHAT_DTO.md`). `CompactionHandoff.continued` reads it from the
row's `closed` and `session`. It is named only when the earlier conversation was
captured for the same agent and client. A replacement that failed records
neither id.

## The owner's Chat messages during a compaction

While a context or owner compaction is waiting to open, managed Chat holds the
owner's messages and file uploads. A held message does not wake or reach the
conversation being closed. Once the fresh conversation's opening is confirmed
and its native binding is live, held messages enter the ordinary input queue in
the order sent, behind the opening. Nothing is held while the compaction cannot
move on without the owner's message: when the agent is asleep and the handoff is
neither filed, being replaced nor staged, the message wakes the agent as before
and the controller asks for the handoff again. Files are saved with that compaction's
receipt binding, and their references travel in the held message text. If the
handoff expires, is abandoned, or the agent moves to another conversation, the
held message becomes undelivered and is never forwarded elsewhere; Chat offers
the owner Resend.

The application's own notices (inbox, reminders, extensions) are not sent from the
ask until the fresh conversation has its opening. Their senders ask again, so the
fresh conversation gets them. They are held for at most 15 minutes
(`CompactionController.holds_notices`), whatever keeps a replacement from ending.

## Turning it on

`QORQUT_OWN_COMPACTION` in the service's environment decides:

| Value | What runs |
|---|---|
| `0` | Nothing here. The client compacts as before. |
| `1` | This compaction, with the client's own left in place behind it. The client can still compact before a slow handoff finishes. |
| unset or `only` (the default) | This compaction, and every agent's Claude session is started with `DISABLE_AUTO_COMPACT=1`, so the client never compacts on its own, neither at its limit nor while idle (checked in Claude Code 2.1.328). The client's own `/compact` remains available in Terminals mode; managed Chat's `/compact` asks Qorqbot for a handoff. |

Preparation writes `autoCompactWindow` to the Claude launch settings in both
Chat and Terminals modes (`580000` for Ordubashy and `460000` for every other
agent and session). This gives Claude Code a 60,000-token margin above
Qorqbot's handoff limit when Claude's own automatic compaction is enabled. The
client can reserve tokens within that window. This setting neither enables
automatic compaction nor changes the model's actual capacity. It applies only to
Qorqbot launches.

The variable for `only` comes from the client table
(`managed_runtime/clients.py`, `launch_environment`). The managed runtime asks
`CompactionController.replaces_client` at each start of a session, so a change
of the value applies from the session's next start.

Codex has no switch that turns its own compaction off. With `only` its session
is started with `-c model_context_window=2000000` instead
(`own_compaction_arguments`). Codex cuts the number back to the model's own
maximum and compacts when the context reaches the lower of 90% of the window and
the usable window it reports, so on OpenAI's models the reported window becomes
828,400 and `limit()` stays 400,000 (520,000 for Ordubashy). An earlier check on Codex 0.170.0
with the old 300,000-token limit and a 272,000-token model window ran twice
(asked at 306,031 at the end of a turn and at 312,373 in the middle of one,
filed, replaced, the cut job finished in the fresh conversation), the context
went up to 322,660 and Codex never compacted by itself, where the same model
unraised compacts at 244,800. The same flow ran three times with a model served
by another provider through a model file.

On a model whose window cannot be raised (its maximum equals its window) Codex
still compacts by itself; the driver sees the `contextCompaction` item, the host
counts it in `status.client_compacted`, and the service logs one warning line
naming the agent and the conversation. A compaction asked for with `/compact` is
not counted. A model file that names no maximum gets the whole number, so
`limit()` is 400,000 (520,000 for Ordubashy) for it whatever the model can really hold. With `1` the
window is left as it is.

The Codex driver reports the context size while a turn runs, each time it has
moved by 10,000 tokens, as the Claude Code driver does, so a long turn is asked
for its handoff when it crosses the limit and not when it ends. Every Codex
session is also started with `-c project_doc_max_bytes=1048576`: Codex otherwise
stops reading the instruction file at 32 KiB without saying so.

The last messages come from the client's own file: the Claude Code transcript or
the Codex rollout (`response_item` messages, tool calls and their outputs).

When Claude or Codex resumes the same conversation, the start context begins with a note naming the cut-off time and, when a
tool was running, its name. It is given when the client's last turn was interrupted, no owner or system input followed, and
Qorqbot ended that session within 15 seconds. The note says the interruption came from the restart and asks the agent to check
before repeating anything that was running. An owner Stop followed by a later idle close does not meet this rule.

## Checking a change to the handoff

`app/scripts/compaction_harness/` replays recorded compactions. For each one it
builds what the next conversation would start with under the client's summary
and under a filing, asks the same questions of both, and has a second model mark
the answers. It calls the Claude Code CLI on the installation's own sign-in, so
a run uses plan usage. Its output holds private conversation text and belongs
outside the repository.

## Known limits

- Only the Claude driver reports the context size while a run goes on.
- A full-context error is read only from a running session's last turn. If the
  session closes before the controller reads it, nothing starts until a later
  turn fails the same way.
- The host keeps only the last turn and the controller reads it every 5 seconds,
  so a turn that completed and was followed by a context error within one read
  counts as no completed turn.
- With `only`, nothing compacts the conversation if this flow keeps failing: it
  grows towards the model's own limit until a replacement succeeds.
- While the indexer catches up on a backlog larger than the reader's window cap,
  assistant text after a request in the unscanned gap can appear until indexing reaches it.
- A fresh conversation that came up and bound but did not take the opening (the
  host failed between the two) runs without the handoff. Its row stays
  unopened, the Task notes are already written, and the next handoff lists the
  same messages again.
- Work that is on no Task and that the agent leaves out of `not_recorded` is
  lost, as it would be in any summary.
