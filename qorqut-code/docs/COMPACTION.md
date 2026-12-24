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
| The startup briefing (startup inventory, team current work, management intake) | Carried in the opening, composed when the opening is composed, in its own `<qorqut-startup-briefing>` block after the `<qorqut-handoff>` block. When it cannot be composed, is empty, or is longer than 20,000 characters, the block holds a fixed pointer text instead. |

For an existing conversation, Qorqut's wake notice carries the same briefing block
when the work state changed or the last delivered briefing is unknown. An owner
Chat message opens the session as itself and carries no briefing.

No model writes a summary of the conversation.

## When

`native_chat/compaction.py` asks for the handoff when the context holds
`limit()` tokens: 300,000 (`LIMIT_TOKENS`). A model whose own window is small
gets less: 70% of that window, or 45,000 tokens before its end, whichever
comes first.

An earlier wrap-up notice goes out 50,000 tokens before that limit, provided
that point is at least half the limit. With no reported window, or a window of
1,000,000, the notice is at 250,000 tokens; with a 200,000-token window it is
at 90,000. A 100,000-token window gets no earlier notice. The agent is asked to
finish an almost-ready owner answer and avoid starting long work.

The context size comes from the client. The Claude driver reads the `usage` of
every model request of the session itself (not of a subagent) and reports it in
a `usage` event each time it has moved by 10,000 tokens, and again when a turn
ends. The host keeps the last reading in `status.usage`
(`{tokens, window, at}`). A session whose client reports nothing is never
compacted this way.

## The flow

The controller's `step` runs on every pass of the native Chat backend. It never
waits. Every agent with a running session has a flow of its own, and one agent's
flow, failure or timeout never touches another's. One row of `compactions` per
agent is its whole durable state.

An agent with a flow is read on every pass. The agents with a running session and
no flow are looked at once every 5 seconds (`CHECK_SECONDS`): the state folders
list the running sessions, and each one is asked for its state. A session that is
not running is never read, started or woken.

Before the handoff limit, the wrap-up notice is sent once per conversation. It
creates no flow or `compactions` row. A refused send is retried, and its fixed
message id lets the host discard a repeat after a service restart.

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
3. **Stop.** After the filing the controller waits for the turn to end. A turn
   that goes on for two minutes is interrupted. The client ends a conversation
   with the turn that filed the handoff, so a conversation that has gone is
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
counted towards the unreachable alert. It closes only the conversation it was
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

## Turning it on

`QORQUT_OWN_COMPACTION` in the service's environment decides:

| Value | What runs |
|---|---|
| `0` | Nothing here. The client compacts as before. |
| `1` | This compaction, with the client's own left in place behind it. The client's own compaction has come at about 330,000 tokens, only about 30,000 after this one asks, so a slow filing can be overtaken by it; the handoff is then filed from the client's summary. |
| unset or `only` (the default) | This compaction, and every agent's Claude session is started with `DISABLE_AUTO_COMPACT=1`, so the client never compacts on its own, neither at its limit nor while idle (checked in Claude Code 2.1.328). The client's own `/compact` remains available in Terminals mode; managed Chat's `/compact` asks Qorqbot for a handoff. |

The variable for `only` comes from the client table
(`managed_runtime/clients.py`, `launch_environment`). The managed runtime asks
`CompactionController.replaces_client` at each start of a session, so a change
of the value applies from the session's next start.

Codex has no switch that turns its own compaction off. With `only` its session
is started with `-c model_context_window=2000000` instead
(`own_compaction_arguments`). Codex cuts the number back to the model's own
maximum and compacts when the context reaches the lower of 90% of the window and
the usable window it reports, so on OpenAI's models the reported window becomes
828,400 and `limit()` stays 300,000. Checked on Codex 0.170.0 inside a Qorqbot
installation with one of OpenAI's models (window 272,000): the flow ran twice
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
`limit()` is 300,000 for it whatever the model can really hold. With `1` the
window is left as it is.

The Codex driver reports the context size while a turn runs, each time it has
moved by 10,000 tokens, as the Claude Code driver does, so a long turn is asked
for its handoff when it crosses the limit and not when it ends. Every Codex
session is also started with `-c project_doc_max_bytes=1048576`: Codex otherwise
stops reading the instruction file at 32 KiB without saying so.

The last messages come from the client's own file: the Claude Code transcript or
the Codex rollout (`response_item` messages, tool calls and their outputs).

## Checking a change to the handoff

`app/scripts/compaction_harness/` replays recorded compactions. For each one it
builds what the next conversation would start with under the client's summary
and under a filing, asks the same questions of both, and has a second model mark
the answers. It calls the Claude Code CLI on the installation's own sign-in, so
a run uses plan usage. Its output holds private conversation text and belongs
outside the repository.

## Known limits

- Only the Claude driver reports the context size while a run goes on.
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
