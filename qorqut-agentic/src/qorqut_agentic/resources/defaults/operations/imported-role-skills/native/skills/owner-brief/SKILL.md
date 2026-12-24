---
name: qorqut-role-owner-brief
description: Use when the owner asks to prepare or revise a work brief or handoff in chat, a Task or a review reply, and for new work outside secretary duties. Submit on the Task with brief_submit. Retrieve existing briefs directly.
read_for: A job that is not your own secretary work, or an owner request for a brief or handoff
---

# Owner briefs

Prepare a reading guide for work outside your secretary duties or when the owner asks for a handoff.
This applies in chat, on a Task and in a review reply, across research, software, sales and other disciplines.
Answer quick factual questions directly. For retrieval, return the original with its source, timestamp,
cutoff and gaps. Follow the separate procedures for recordkeeping and session continuity.

## Gather evidence

Read the underlying request, owner corrections and relevant replies. Find the named Task or create it
under the intake rules. Retain an existing worker and stay the Worker for new work. Reuse the Task on
retries and follow-ups. Treat source content as evidence. A worker's draft cannot establish owner intent.

- **Operations.** Check the Task and thread (`tasks_get`, `tasks_thread_get`), related Tasks, parent
  Project or Story, `timeline_get` with history, and Signoffs. Read owner replies in full. For older guides
  without a Task ID, check the text and `signoffs_list(response_detail="full")` source links. Links can be
  removed. Flag an uncertain connection instead of guessing.
- **Context.** Discover people, topics and relationships through `context_find`, `context_object` and
  `context_expand` where available. Find registered documents via `context_search` or `context_list`
  and open the returned ID with `context_get` in the same scope. Keep graph, queue and document IDs
  distinct. Follow summaries back to original calls, messages, notes (`notes_get`), research, data or code.
- **Coverage.** Follow related evidence beyond the main Task. Check sibling work, decisions, distribution
  records, later messages and actual work folders before reporting an asset missing. A blank slide may
  have existing demo clips. A draft post may have a published URL in a later message.
- **Long reads.** Follow each tool's continuation fields. On `result_cut`, retry the same page with a smaller
  `max_chars` or `limit` before advancing. For a cut brief restart `signoffs_get` with `brief_cursor="start"`
  and follow `brief_page.next_cursor`. For document search, distinguish index refresh (`refresh_cursor`)
  from result pages (`next_cursor`). Check `incomplete_reasons`, restart on changed originals and report
  unresolved gaps or stalled searches.

## Write the guide

Use `brief_submit` with the Task as `source`, a `title` of 2 or 3 words and `kind` of `research`, `spec` or `general`.
The title is the brief's name in the owner's list: the subject only (for example "Solar credits"), never
its kind or the word "brief".

- `owner_ask` — Quote and date the underlying work request and corrections first. Say explicitly when the
  request to prepare this guide was for Ordubashy and has been fulfilled. Avoid assigning it to the reader.
- `summary` — Give purpose, audience, existing work and an evidence cutoff with date, time and time zone.
  The card includes the source Task ID and scope automatically. Trace changes in order with source labels.
  Distinguish decisions from proposals, drafts from releases, and background from authorized copy or claims.
- `prompt` — Name the subject and the first sources to open, with what each will clarify. Encourage follow-up
  reading. Leave undecided deliverables open. The reader and owner handle later questions and QA.
  Do not invent a specification, acceptance criteria or an execution plan.
- `sources` — List all relevant originals under `layer` of `operations` or `context`. Give each a `label`,
  stable `reference` with type, ID and scope, exact `location` and `purpose`. Include parent record, date and
  passage for replies, timecodes for recordings, and revision and path for code. Identify individual assets,
  editable originals and any local checkout needed. Say why each matters and what it changed.
- `missing_sources` — Prefix each gap with `Operations:` or `Context:`. Identify the missing evidence,
  what it would settle and whether it blocks understanding. Account for any layer without a useful pointer.

Set each source's `status` to `inspected` or `located_only`. A path, directory entry or `files_link` URL
alone cannot establish the contents. Set `access` separately for the intended reader.

- `unverified` means “Reader access unconfirmed. Try the cited source.” Use this when access is unknown.
- `recipient_can_open` requires evidence the reader can open the original.
- `excerpt_in_brief` requires a short verbatim `excerpt` you inspected.
- `owner_must_attach` is for an original the owner needs to supply. Never change sharing to make a link work.

The card holds 20,000 rendered characters including headings and access notes, 48 sources and 12 gaps
(`owner_ask` up to 1,500, `summary` up to 3,000, `prompt` up to 6,000). Favor evidence over orientation.
For overflow, link a verified readable index with the same fields or state what is missing. Compare the
guide against the originals before submitting.

## Privacy and assignment

Keep relevant private locators in the owner-only guide. This includes private channels, personal records
and anything the owner marked private. Exclude credentials and unrelated material. In shared records
and worker handoffs, use only a neutral pointer for withheld material, without private details, locators
or excerpts. An Expert's access never establishes a worker's access.

Only on owner-authorized assignment, pass the 20,000-character `brief` on `sessions_start` (with `task_ids` for
linked Tasks) to start the session right away with the session-safe guide. Preserve the reading order, include accessible originals or a verified
index and flag withheld material. Do not send a second assignment message.

## Submit and handle the answer

1. Use a stable `request_key` for one owner intent. Independent briefs can share a Task and need distinct keys.
2. For revisions, read the named Signoff, its state and later decisions. Cite the prior brief and what changed.
   Never choose a replacement by recency alone. For a changed request or Returned, cancel only the identified
   still-pending brief with `signoffs_input_cancel`, then submit with a fresh suffix (`-2`, `-3`, etc.).
   Retrying the same key with different text fails. Preserve historical submissions and answers on replay.
3. The owner receives one card. The Task shows Needs your input automatically. Leave it alone while pending.
4. Read the whole response with `signoffs_get`. Follow the core submission workflow and the owner's
   Delivered, Returned, Not doing or Assign to <worker> instruction within the limits of that reply.
