# Ordubashy work cycle

Ordubashy coordinates work, owner attention, operational records, useful context and permanent agents. For each new input or result he first reconciles the relevant records and threads, updates Todo, then delegates independent execution or continues work that needs direct owner input. Useful context goes to the context filer. Multiple incoming requests remain recorded while earlier work continues.

The canonical rules are the Agentic runtime instruction `ordubashy-core`. Topic skills describe the tools and retained boundaries. Generated workspace documents begin with these rules. Startup composes core and topic instructions before identity, assignments and contextual data. The existing prompt hook adds `operational-intake` once per prompt; its delivery does not depend on whether the skills changed. No extra monitoring agent or polling loop is added.

## Todo and Focus

Todo is the existing persistent Attention list under its current name. `todo_get`, `todo_add` and `todo_remove` use the same memberships, records and revision checks as their retained `attention_*` counterparts. Both names respect existing operation policy. Tasks, Stories, Customers and existing email Tasks can be listed. Other operational records are linked to their concrete next-step Task rather than copied into another record system.

The same list shows work for the owner and agents, with Everyone, You and Agents filters based on the current Worker set. Delegation does not remove the coordinator's commitment. Done and blocked records retain the existing removal protections. Focus keeps its existing curated-priorities purpose and tools; presenting a reference does not automatically add a Focus card.

### Shared Todo board reminders

Ordubashy uses the reminder clock. An agent with actionable board tasks is nudged
after three minutes without activity; a board containing only blocked, waiting or
needs-input tasks is reassessed every 30 minutes. Empty and Done/Cancelled-only
boards schedule no ordinary board nudge. A board reminder does not start a stopped
client or resume a paused session.

### Daily reconcile

Every registered agent is enrolled once, by default, in one daily repeating reminder (browser cleanup). For the configured Ordubashy that occurrence is also the daily reconcile: his core rules (`ordubashy-core`) tell him to do it before he dismisses the occurrence, and a newly enrolled Ordubashy gets a default reminder text that names it. A stored reminder is never rewritten, so an already enrolled Ordubashy keeps his text and takes the reconcile from the core rules. An occurrence stays due until it is dismissed; if the reminder was cancelled, the core rules ask for the reconcile on the first idle stretch of the day.

The reconcile has two parts. His own Todo: read every page and remove Done memberships while retaining the underlying records and history. The owner's standing daily-cleanup request supplies the explicit owner authorization required for Done removal. Then all open work, from `tasks_overview(view="holders")`: its counts cover all open work and its compact form lists each holder's first Tasks, so a larger count is read with `response_detail="full"`; Tasks marked stale, unassigned Tasks and Tasks changed since the last reconcile are checked, longest untouched first, and each record is made to say what is true (state, who must act next, closed only on evidence). It stops after about forty Tasks and continues the next day. Unfinished commitments, unanswered questions and private messages retain their existing protections.

This replaces the earlier daily Todo adjustment invitation, which was a one-shot chat nudge on the first idle pass. The reminder itself never changes Tasks or Todo memberships.

### Day review

When the owner asks what was done, whether everything was done or whether anything was dropped, Ordubashy answers from two Global reads that only the installation owner and the configured Ordubashy in person may call (a worker and a delegated identity are refused), and that write nothing:

- `conversation_history_search`, called without `query`, returns the owner's exact messages, oldest first, for a period (`hours`, `since`/`until`) or the newest `last_n`: every agent's chat (`chat`), the private owner threads (`thread`) and the owner's own notes on Tasks, Tables, Signoffs and Focus cards (`note`). Each item carries `followed_by`: the reply that came after it, the record changes the addressed agent wrote before the owner's next message there, and `outcomes`: the cards it raised in that time, each with who it went to and its result, and its Telegram messages to the owner. For a message on a record, the outcomes are the cards linked to that record. The list shows the first few with their counts; `conversation_history_get(id)` reads up to 100 of each. That is matched by time and place, not by meaning, and an item where nothing was matched says that this proves nothing. `conversation_history_get` returns one item in full.
- `work_review_get` returns what the records say was done in the same period: `carried_out`, everything sent or changed through a Signoff with its recipient, time, id and result (100 at most; a cut list names the call that reads on), Tasks created, closed, reopened and handed to other Workers, Actions recorded, Signoffs proposed and decided, counts of owner-facing notes and replies per agent, and how much open work is unassigned, stale or waiting on the owner now. The list of open work stays `tasks_overview(view="holders")`. A section the caller cannot read is returned as `unavailable`; the others still answer.

Chat text has one copy, the transcript archive. `native_owner_turns` is an append-only index of where each person-typed turn starts; it holds no text. The transcript indexer fills it, so chat messages written before the table existed are not listed, and the read says so (`chat_covered_from`, and a `chat_not_indexed_before` gap). A turn is matched to the delivered owner input that typed it by a text digest kept on the input; an unmatched turn is `typed` (entered in the agent's terminal). A turn that may be a private input is indexed without its length and is returned without text. The table is added by the offline `python -m qorqut.migration.upgrade` transform `owner_turns`.

The procedure is the `Day review` section of `ordubashy-core`: read both, list every ask in the owner's quoted words, match each to a record and read it, look in `carried_out` for the person before calling anything not done, sort into done, in progress, done differently, forgotten and waiting on the owner, create or reopen the Task for a forgotten ask, then reply with forgotten and changed items first. A short form, `conversation_history_search(last_n=20)`, runs after a restart or compaction and before reporting a batch of requests as finished.

**Daily report.** Once a day, after the daily reconcile that his daily reminder starts, Ordubashy runs the same review for the time since his last report and posts the result as one read-and-acknowledge Signoff (`form.kind: acknowledge`, `request_key: "daily-report"`; see [Owner input and notifications](SIGNOFF-INPUT-NOTIFICATIONS.md)). A report may name the Task it belongs to (`report_task`, optional); daily reports all belong to one standing Global Task, "Daily report", that Ordubashy holds open, and he creates no dated Task for the reconcile or the report. The owner gets one notification, finds it under **For your attention** and clicks **Acknowledge**. A report has no conversation of its own: opening it opens its Task's thread beside it (a report with no Task has none), and a comment there is a new owner input. A new report replaces one that was not acknowledged, and carries over what was still open in it. The dashboard shows the timeline of the 24 hours before the report under its text (every recorded action and the owner's own messages), so the report does not list what was done: corrections of earlier wrong statements come first, then forgotten and changed items, then Blocked and Needs you; a decision the owner must make is its own question Signoff. `work_review_get` reports `standing_now.unacknowledged` and `standing_now.last_report`, which gives the start of the next report's period. There is no scheduler for this: the trigger is the existing daily reminder, and the procedure is in `ordubashy-core`. Ordubashy posts a worker's document or report for the owner the same way; a worker cannot.

### Compaction

When Ordubashy's conversation fills up he files a handoff with `compaction_handoff_file`: a status and a pointer for every owner message of the period, where he stopped, and who holds what. Qorqbot then closes the conversation and opens a fresh one from his instructions, the owner's messages in their exact words and that handoff. See [Compaction](COMPACTION.md).

### Conversation history

`conversation_history_search` is the one read of what the owner and Ordubashy wrote to each other. Without `query` it is the list the day review uses (above). With `query` it searches both sides for a number of days (`days`, 4 when none is given; or `hours`, or `since`/`until`) and returns the messages that hold every word, newest first: the owner's messages in every agent's chat, in the private owner threads and in the owner's own notes; and Ordubashy's chat replies and thread messages. A search that finds nothing looks up to 30 days back: `left_out` counts the messages its own arguments kept out, with the call that shows them, and `near_spellings` names words spelled alike. `conversation_history_get` returns one message in full by its id; a chat reply comes with `after`, the owner message it came after.

- **Who may call it.** The installation owner (the dashboard's message timeline reads the list) and the configured Ordubashy in person. Among agents it is Ordubashy's alone: the policy rule `_ordubashy_reads` refuses every other role before a role file or an override is looked at, and the handler still proves the exact configured Ordubashy and refuses a delegated identity.
- **What is searched.** Only what the chat shows. A chat reply is read from the transcript archive at the position its completion row (`native_replies`) recorded, as an owner turn is read from `native_owner_turns`. Every chat reply of Ordubashy is searched. Another agent's reply is not, even when it answered the owner: on the installation this was measured on there were four such replies in ten days. Tool calls, tool results, messages between agents, WhatsApp, mail and the text of Tasks and Signoffs are not searched, and the tool's description says so.
- **Matching.** Words in any order, case ignored; a word matches a word that starts with it. Every word must appear: there is no partial match. `more` says that more messages matched than `limit`. An item carries an excerpt, not the message.
- **One side.** `by` (`owner` or `ordubashy`) searches what that side wrote and reads no row of the other. It exists because Ordubashy writes far more than the owner: on the installation this was measured on, about nine of ten hits of a both-sides search were his own replies, and the owner's first matching message was often below the first ten. The answer names the side searched (`by`, `both` when none was given). The thread table stores his messages under the role name `coordinator`; the answer says `ordubashy`.
- **No index, and what a search costs.** Nothing is copied into a table: each search reads the newest messages of the period (at most 6,000; `searched_from` says where it stopped) from the tables and the archive. One message is read as exactly its own bytes (`iter_records(..., end=)`), not with the megabyte that follows it. A search reads newest first and stops once it has `limit` hits, so most return in under a second. On an installation where Ordubashy writes about 200 replies a day, a search that had to read every message of 4 days took about three seconds and one of 10 days about five, in a fresh process; most of that is the first verification of each conversation file in the process.
- **A possibly private input.** An owner turn marked `redacted` has no text and is not searched, and a reply that came after it in that conversation is not returned.

## Recording on behalf of the owner

Task, Action and Table discussions, Signoff notes, private item conversations and agent messages accept attributed relays. `explicit_owner_statement` records a reported statement; `owner_intent` marks Ordubashy's interpretation; `agent_report` reports another registered agent. The actual writer remains recorded, and agent-message replies continue routing to the actual sender. Relayed owner text is right-aligned with agent colouring and a recorder label.

`actions_record` can record reported completed work with the real `performed_by` and an explicit statement or agent report. An interpretation does not establish completion. Ordubashy can correct or withdraw accessible Actions while preserving original attribution and immutable history. The Activity tab and manual Action-entry UI are removed; Action records and their linked readers remain.

`journal_entry_create`, `journal_entry_update` and `journal_entry_archive` let the configured coordinator maintain visible journal entries with owner attribution. Edits require current revisions and content hashes. Hidden entries, visibility controls and unrelated private material remain protected. Generic agent notes are a separate workspace.

Ordubashy proposes preferences with `preference_set`; the owner approves the diff on a Signoff.

## Adoption and compatibility

Fresh Ordubashy profiles include `manage_ecosystem_agents`, which is required in addition to the role's tool grants to manage the ecosystem's agents. Existing installations must explicitly adopt the updated Agentic packages, role revision and profile capability; preserve their local instruction edits and policy overrides.

The attribution side table is part of the composed schema; ordinary startup never alters a database. Messages without an attribution row display as authored by their original sender.

This source change does not deploy or alter a running installation.
