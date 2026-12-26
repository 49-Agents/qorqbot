# The Trace

The Trace is one ordered record of what every agent saw and did: what the owner told it, what it replied, every tool
call with its input and result, messages between agents, the owner's Signoff answers and comments, inbox arrivals,
restarts and handoffs. It is built from what Qorqbot already keeps (the captured transcripts of every agent and a
few operations tables). It is a derived, rebuildable index: deleting it loses nothing.

It is not the Task/Project **Timeline** (the decisions and facts Ordubashy files on an item). The two names must not
be mixed in code, tool texts or docs.

First reader: the Learning Applier, through the read tools in §5. There is no dashboard page for it.

## 1. Store

- File `operations/.runtime/trace.sqlite3` (WAL), owned by the service. It is derived, so it gets no store-upgrade
  step and no history catalog entry. Delete the file and it rebuilds.
- Opened like the other derived stores under `operations/.runtime/` (follow the existing pattern; see
  `context-search.sqlite3`).
- Schema version: `PRAGMA user_version`. A file of another version than the code's (a higher code version, or a file written by
  newer code) is dropped and rebuilt. Readers open it read-only (`trace.store.open_trace(readonly=True)`) and never repair it.
- An `events_text` row is addressed by a rowid taken from the event id, so a rewritten event replaces its row without a scan;
  search with `events_text MATCH ?` and join `events_text.id` to `events.id`.

```sql
CREATE TABLE events (
  id              TEXT PRIMARY KEY,       -- sha256("{source}|{kind}|{sub}") hex, first 32
  ts              TEXT NOT NULL,          -- UTC 'YYYY-MM-DDTHH:MM:SS.ffffffZ' (one format, always)
  ts_end          TEXT,                   -- tool calls: when the result came back
  agent_id        TEXT,                   -- the agent whose transcript or record this is (NULL: owner-only records)
  actor           TEXT NOT NULL,          -- 'owner' | 'agent:<agent_id>' | 'system' | 'peer:<name>'
  target          TEXT,                   -- same forms; recipient when there is one
  kind            TEXT NOT NULL,          -- §2
  summary         TEXT NOT NULL,          -- one line, at most 200 chars, never empty
  full            INTEGER NOT NULL,       -- 1 = shown in full by default (§4)
  conversation_id TEXT,                   -- transcript conversation (Claude session id / Codex thread id)
  turn_id         TEXT,
  refs_json       TEXT NOT NULL DEFAULT '{}',   -- §3
  source          TEXT NOT NULL,          -- 'archive:<provider>/<conversation>#<offset>+<length>' or 'db:<table>#<id>'
  producer        TEXT NOT NULL           -- 'transcript' | 'records'
);
CREATE INDEX events_ts ON events(ts);
CREATE INDEX events_kind_ts ON events(kind, ts);
CREATE INDEX events_conv ON events(conversation_id, ts);
CREATE TABLE event_agents (               -- every agent an event belongs to (sender and recipient, proposer, ...)
  event_id TEXT NOT NULL, agent_id TEXT NOT NULL, PRIMARY KEY (event_id, agent_id)
) WITHOUT ROWID;
CREATE INDEX event_agents_agent ON event_agents(agent_id, event_id);
CREATE VIRTUAL TABLE events_text USING fts5(id UNINDEXED, text);   -- for trace_search (§5)
CREATE TABLE index_state (producer TEXT, source TEXT, position TEXT, updated_at TEXT, PRIMARY KEY (producer, source));
```

**What the index stores.** It stores the one-line summary, refs and source pointers. It stores no bodies. A body (a
message text, a tool input or result, an email, a handoff, a thinking summary) is read when needed from the captured
transcript by `source` (byte offset and length of the record's line in the archived `payload.raw`), or from the
operations table row. `events_text` holds the text used for search: messages, summaries, tool inputs and the first
2,000 chars of tool results, each event's text cut at 50,000 characters.

For an event of the records producer (`db:` source) the text the read tools show as its body is its `events_text` text, which
the producer composes (the summary line, and the owner's words or the draft values when the kind carries them).

**Writes.** Writers use `INSERT OR REPLACE`, so re-indexing is idempotent.

## 2. Kinds

Producer `transcript`: one pass over each archived transcript, Claude Code and Codex.

| kind | from | default |
|---|---|---|
| `owner_message` | the owner's chat or Telegram input in this agent's session (`refs.via` chat / telegram / typed). What a session got from its manager is recorded the same way; a read names the manager as its actor | full |
| `owner_interrupt` | "[Request interrupted by user]" | full |
| `assistant_text` | the agent's text; `refs.final` true when it ends the turn (a reply) | full if final, else one line |
| `thinking` | a thinking block; summary "thinking · N s · T tokens"; body = its text when the transcript has any | one line |
| `tool_call` | a tool use paired with its result (`ts_end`, `refs.tool`, `refs.status`, `refs.is_error`) | one line |
| `agent_message_sent` | `agents_message_send` and `management_message_send`; `target` = recipient (`agent:<id>`; `peer:<name>` when only a name is known); the recipient is in `event_agents` too | full |
| `signoff_raised` | `signoffs_input_create` and the other `signoffs_*_create` calls; `refs.signoff_id` | full |
| `email_read` | the mail-read tools: `fastmail_message_get`, `fastmail_thread_get`, `gmail_message_get`, `gmail_thread_get`, `gmail_messages_search` and the Claude.ai Gmail connector's get, search, list and read tools | one line |
| `browser_action` | `browser_turn`, the other `browser_*` tools, `agent_browser_manage`, `website_sign_in`; summary lists the commands | one line |
| `nudge` | `<qorqut-system-input type="inbox_nudge">` (`refs.nudge_attempt_id`, `refs.inbox_event_ids`) | one line |
| `bootstrap_recovery`, `wake`, `handoff_request` | system inputs | one line |
| `session_start` | a new conversation; body = the start or handoff text it received | one line |
| `system_notice` | task notifications, API errors, update notices, peer messages (actor `peer:<name>`) | one line |

Every other tool call is a `tool_call`, `whatsapp_read` included (`refs.tool = whatsapp_read`; the summary keeps its counts). A
call left without a result when a new turn begins is one `tool_call` with `refs.status = no_result`.

Producer `records`: the operations database, only for what transcripts lack. The text of such an event that the read tools
show as its body is its `events_text` text (see section 1). "Transcript first": anything an agent
did is a transcript event, and the row it created is only linked in refs, never emitted.

| kind | from | default |
|---|---|---|
| `signoff_answered` | the owner's decision on any card (`decision_json`): choice, answers, draft values | full |
| `signoff_note` | an owner comment on a card not folded into an answer | full |
| `signoff_draft_edit` | the owner's draft edits and amends | full |
| `signoff_outcome` | applied / failed / cancelled / conflicted, with the job's finish | one line |
| `owner_action` | owner dashboard actions from owner idempotency receipts not covered above | full |
| `agent_message` | `agent_messages` whose sender is NOT an agent with a captured transcript (owner, system) | full |
| `thread_comment` | task-thread comments by the owner or system (skip relay copies: `attribution_json.kind = explicit_owner_statement`, `owner_intent`) | full |
| `telegram_in` | inbound owner Telegram messages (merged at read with the `owner_message` that carries the same `refs.telegram_message_id`) | full |
| `inbox_event` | each inbox delivery to an agent (`refs.acknowledged_at`, `refs.nudge_attempt_id`, `refs.event_type`) | one line |
| `process_start`, `process_end`, `compaction` | `native_sessions`, `compactions` | one line |

## 3. Refs

`refs_json` keys are used as listed. Writers may add more. The transcript producer adds: `sub` (which content block or merged
input of the record the event is; with `source` it identifies the event), `result_source` (the source of the record that holds
a tool call's result), `result_persisted` (the file of the archived `tool-results/` folder that holds a result Claude Code moved
out of the transcript) or `result_persisted_missing`, `server`, `native_reply_id`, `entered_session_at` (when an input reached
the session, if it differs from the time it was queued), `queued_mid_turn`, `record_uuid`.

| Group | Keys |
|---|---|
| Items | `task_id`, `task_title`, `project_id`, `signoff_id`, `signoff_title` |
| Tool calls | `tool`, `tool_use_id`, `status`, `is_error`, `duration_ms` |
| Inputs | `native_input_id`, `source_key` |
| Nudges | `nudge_attempt_id`, `inbox_event_ids` |
| Telegram | `telegram_message_id` |
| Conversations | `prev_conversation`, `next_conversation`, `compaction_id` |
| Messages | `final`, `via` |
| Thinking | `thinking_ms`, `thinking_tokens` |
| What made it | `model`, `effort`, `provider`, `account` |
| Email | `email_subject`, `email_from` |

**What made it.** Every event the model itself produced (its text, its thinking, and every tool call under whichever kind §2
gives it) carries the model, its effort level, the provider and the signed-in account. `account` is the client's account id,
never an email address. For Claude Code, model and effort are on the event's own record; provider and account are on the
client's records before it. For Codex, model and effort come from the turn and the provider from the session; Codex does not
record which account made a turn, so `account` is missing there. A key the transcript has no value for is left out. Events
indexed before these keys existed have them only after their conversation is read again.

## 4. Full by default

`full = 1` covers the owner's messages, the agents' messages, anything the owner interacted with,
and the owner's own interaction (a reply, a comment on a Signoff). `full = 0` covers everything else: thinking, tool
calls, emails read, browser actions, inbox, sessions and notices. These show as their summary line until expanded.

## 5. Read tools (Learning Applier only)

All five are read-only operations, listed in `EXPERIENCE_WORK` in `composition/policy.py`. Agent arguments take the
agent's name or id. Times are ISO; a bare date or time is read in the owner's zone, and output times are shown in the
owner's zone with the offset. Every result stays under 30,000 characters (the MCP layer cuts at 40,000).

- `trace_overview(from, to, agent?)`:
  - events per agent, per hour and per kind;
  - failed tool calls per tool and error code;
  - conversations started and restarts;
  - the busiest hours.
- `trace_read(from, to, agent?, kinds?, expand?, cursor?)`: one page in time order, ending with `next_cursor`
  while more remain.
  - Each line has the time, the actor and target, the kind and the event id.
  - `full = 1` events carry their whole text. Others carry their summary.
  - `expand` lists kinds (or `all`) whose bodies are included in full on this page, for example
    `expand=["thinking","tool_call"]`.
  - Inbox loops (a nudge, the agent's `inbox_*` calls and the inbox events they handled) fold into one line
    "inbox · n items · cleared in s".
  - An owner Telegram message and its in-session copy show as one line.
- `trace_open(event_id, part?, cursor?)`: one event with its whole body, paged when large. `part` picks input,
  result, text or handoff.
- `trace_search(text, from?, to?, agent?, kinds?, cursor?)`: matching events (summary line plus a short match
  excerpt and event id), newest first, paged.
- `instruction_at(time, agent?, path?, cursor?)`:
  - `time` is ISO; a bare date or time is read in the owner's zone, and it must have passed;
  - without `path`: the instruction pieces that were in force at that time (shared instructions, the shared instruction
    documents, tool texts, and with `agent` its role brief and skills), each with its commit or version, the time it took
    effect and its size, grouped, with the folder and name to pass as `path`; the release last recorded before that time; and
    the pieces that lived only in the release's own code then and cannot be shown;
  - with `path`: that file's text as it was then, in pages (`next_cursor` is passed back as `cursor`), with its commit, the
    time it took effect and whether it has the hash the change ledger recorded; a renamed file is followed;
  - it says plainly, with the reason, when a text cannot be recovered for that time;
  - the start text a conversation actually received is also in that conversation's `session_start` event.

## 6. Observations carry a class and their events

- New table `experience_classes` (`slug`, `label`, `definition`, `created_by`, `created_at`), seeded with:
  - `owner_complaint`: the owner's complaint
  - `agent_failure`: agent failure
  - `tool_problem`: tool problem
  - `inconsistent_recording`: the same kind of information written in different places or ways
  - `instruction_not_followed`: instruction not followed
  - `wasted_effort`: wasted effort
- The Learning Applier adds classes with `experience_class_add(label, definition)` when none fits, and lists them
  with counts through `experience_classes_list`.
- `experience_observations_submit` (the Learning Applier's own observations) requires `class` (it must exist) and `events`
  (Trace event ids, at least one). `experience_observation_file` (the agents' filings) takes `class` optionally: left out,
  it is taken from `kind` (`owner_complaint`, `agent_failure` and `tool_problem` have a class of the same name; `tool_pattern`
  and `other` have none), and a class that is given must exist; `events` is optional. Observations get `class_id` and
  `events_json`.
- Old observations get a class where their old kind maps one to one (`owner_complaint`, `agent_failure`,
  `tool_problem`); the rest stay without one.
- One store-upgrade step adds the table and the columns.

## 7. Indexing

- A paced step beside the capture indexer (`native_chat` capture `Indexer`; `trace/indexer.py`, run on the native Chat
  backend's pass) indexes what is new: per archived transcript by byte offset, and then the records producer per operations
  table by watermark, within one budget (records, bytes, seconds) per step.
- The first build of an existing installation runs in the same step, in bounded slices, so it never holds the
  writer for long; the newest conversations come first. A failure is isolated per transcript and per record.
- Capture also archives each conversation's `tool-results/` files next to `payload.raw`, so large results can be
  opened. For conversations captured before that, the indexer copies the files from the native folder once per conversation
  while that folder still exists, and reads the conversation again so its calls find them.
- An owner message, nudge, recovery or update notice of the last 48 hours whose `native_inputs` row was written after the record
  was indexed is read again and completed in place (same id).
- Every agent is covered, Claude Code and Codex, current and earlier conversations.
