# On-call

A fast agent that stands in for the owner at the dashboard while it is on. The owner presses one button and talks, and it
answers out loud. Ordubashy's pane has an On-call view, in the look of his chat, with a model (Sonnet or Haiku), the
conversation and a composer. It runs as one managed Claude Code session on the owner's own sign-in, started with the
owner's latest messages, Ordubashy's replies and the usual startup context. **Call** starts it; **Hang up** ends it
completely, and so does a service restart. The finished conversation stays readable until the next call.

## What it does

While on, it is told what happens beside it: what the owner types to Ordubashy elsewhere, Ordubashy's replies, and the
Signoffs he raises. Its tools are its own MCP server's and nothing else; a session that reports any other tool is ended.

| Tool | What it does |
| --- | --- |
| `status` | What Ordubashy is doing, open Signoffs, the attention board, active Tasks, unhandled answers |
| `history_search`, `history_read` | Ordubashy's past sessions, from the Trace |
| `find_operation`, `run_operation` | Dashboard operations, with the owner's powers |
| `ordubashy_send`, `ordubashy_control` | A Chat message as the owner; interrupt, compact, clear or close his session |
| `signoffs_open`, `signoff_get`, `signoff_prepare`, `signoff_confirm`, `signoff_snooze` | Read and decide Signoffs |

A decision takes two steps. `signoff_prepare` changes nothing and returns the sentence to read back, which for an action
says who it goes to and what it is about. `signoff_confirm` acts only after a new owner message that was not sent while
a reply was running (words that only lengthen such a message answer what it answers), and only while the Signoff is as it
was read. A read-back spoken over, or followed by a turn for notes, no longer counts, and On-call is told to prepare it
again; so it is after the owner's Stop. While one waits for its answer, notes wait, up to 30 seconds after each reply and a minute after the read-back. No act runs while the owner has said
something the model has not read. In a call, this and every other act also begins only once the owner has stopped speaking,
and is refused when they said more or stopped the reply meanwhile (`app/qorqut/oncall/HTTP.md`).

Every act is written to `operations/.runtime/oncall/actions.jsonl` with the owner's words, before and after it runs; an
act that cannot be logged is not done.

## A live call

**Needs.** The page opened on the service's own computer or over https, with leave to use the microphone; OpenRouter
connected, which turns speech into text; and, for spoken answers, a Pocket TTS engine with the azelma voice, which does
not come with Qorqbot (its folder: `app/qorqut/oncall/HTTP.md`). Without a usable microphone or OpenRouter, On-call
starts in text and says why. Without the voice the call goes on and answers in text, and says so.

**Listening.** The page finds speech itself (Silero, served from our own origin; its files are fetched when the On-call pane is opened). No audio leaves
the browser before the owner speaks; what they say goes to the `openrouter` extension to be transcribed, and the text is
sent as a message. What was said is sent for transcription at 0.3 seconds of silence; the utterance ends at 0.45 seconds
when that text ends a sentence, else at 0.9. One short word counts. Mute silences the microphone.

**Speaking.** Replies reach the page while they are written and are spoken sentence by sentence, without markdown marks,
link addresses or code blocks; written forms the voice says wrong are put into words first. The voice is one local
process that lives as long as the call and is started again once if it dies. A typed message stops what is being said,
and its answer is spoken. A reply that fails is said in one short sentence.

**Talking over it** pauses the sound at once. A noise lets it go on where it paused. Words drop the rest, stop the reply
and are sent with what the owner had heard of it. An act that is running is not stopped, and words said while On-call
works without speaking join the running turn. A message begun before the replies were heard to their end never answers
a read-back, so a yes counts only after the read-back was heard.

**Its own voice** is kept out by the browser's echo cancelling, stricter detection while it speaks, and dropping what
is nearly all words it just said.

**Notes** of Ordubashy's replies and Signoffs are spoken, but not while the owner speaks, is being transcribed or a reply
is playing, nor for 1.5 seconds after; after a question they wait 8 seconds, or until it is answered.

**The call belongs to the page, not the pane.** The owner can go to any other view; a bar there shows state, time, Mute
and Hang up. When Hang up fails, the pane's message line says so, and the bar stays with the same words and "Try again" while
the pane is off screen. A call in another tab can be hung up from the pane. Closing the tab ends the call, and a call whose page is
gone or cut off for 20 seconds ends itself. After hang up nothing is recorded or transcribed.

Audio and recordings are not written to disk or logged by the service. `times.jsonl` holds delays only.

## Limits

- Not possible through On-call: attachments and uploads, dismissing notifications, marking a Focus item done, draft
  autosave, Expert sessions, chats with other agents, permissions, script schedules, project secrets, retrying a learnings
  intake, sending from the Mail page. Nor changing settings, sign-ins, connection and extension setup, an agent's model,
  app updates and backups, or using the browser live view and terminals.
- With a project named, `run_operation` writes only what `PROJECT_WRITES` in `oncall/operations.py` lists.
- In text, without a call, a reply arrives block by block, not word by word.
- When On-call's tools are out of reach it says so once per outage and goes on.

## Code

`app/qorqut/oncall/`: `runtime.py` and `launch.py` (the session), `http.py` (the routes under `/api/root/oncall`, written
down in `HTTP.md`), `startup.py`, `conversation.py` and `feed.py` (start block and feed), `status.py`, `history.py`,
`operations.py`, `ordubashy.py`, `signoffs.py`, `describe.py` (the tools), `instructions.md` and `instructions_call.md`
(its instructions), `words.py`, `voice.py` and `voice_worker.py` (the call). State and log are in
`operations/.runtime/oncall/`.

`dashboard/js/`: `oncall.js` (the pane and the call bar), `oncall-call.js`, `oncall-call-model.js`,
`oncall-call-speaker.js` and `oncall-spoken.js` (the call in the browser), `vendor/vad/` and `vendor/ort/` (speech
detection; see `dashboard/THIRD-PARTY-NOTICES.md`).

Tests: `app/tests/test_oncall_*.py` and `dashboard/tests/oncall*.test.js`.
