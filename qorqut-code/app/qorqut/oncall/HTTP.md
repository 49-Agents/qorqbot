# On-call: the owner routes

Everything is under `/api/root/oncall`, for the owner's tokenless dashboard only: a request with an `Authorization` header
is refused (403). Answers are the shared envelope, `{"status": "ok", "data": ...}` or `{"status": "error", "error": ...}`.

| Route | Data |
|---|---|
| `GET ""` | the state |
| `GET /history?before=&limit=` | `{entries, older}`, `limit` at most 100 (30 when left out) |
| `GET /events`, `GET /events?call=<session id>` | server-sent events |
| `POST /start` `{model?, effort?, call?}` | the state. `already_active` (409) when one is on, starting or stopping |
| `POST /stop` `{}` | the state. Safe to repeat; also gives up a Start in progress |
| `POST /messages` `{text, idempotency_key, heard?, unclear?}` | the state plus `{message_key, created}`. `session_closed` when off |
| `POST /interrupt` `{spare_acts?}` | `{stopped}`: whether a running reply was stopped |
| `POST /speech` `{session, text}` | the call's voice saying `text`, as sound |
| `POST /alive` `{session}` | `{}`: the call's page is there |
| `POST /hold` `{held, speaking?}` | `{held}` |
| `POST /times` `{transcribed_ms, words_ms, sound_ms, cut_ms}` | `{}` |

The state:

```
{active, starting, session: {id, started_at, ended_at, model, effort} | null, working, activity,
 call, voice, voice_problem, models: [{id, name}], default_model, default_effort, entries, older}
```

- `entries` are the newest 30. `older` is what to pass as `before` for the page preceding them, or null.
- `session` and `entries` are the active session's, or the last finished one's until the next Start.
- `model` is `sonnet` (default) or `haiku`; `effort` is `low` (default), `medium`, `high`, `xhigh` or `max`.
- `call` says the session that is starting or on is a live call. `voice` is `off` (no call), `loading`, `ready` or
  `unavailable`, and `voice_problem` then says why in a sentence (else null).
- `working` is true while a reply is being made or a note waits for its turn; a held note does not count.
- `text` is at most 20,000 characters; `idempotency_key` 8 to 120 characters of `A-Za-z0-9._:-`. The same key with the
  same text answers the same `message_key` with `created: false`; with another text it is `idempotency_conflict` (409).
- `message_key` is the `key` of the owner entry the message became.
- A message sent while a reply is being made is given to the running turn.

An entry:

```
{key, sequence, speaker: "owner" | "oncall" | "note", note_kind: null | "owner_text" | "ordubashy_reply" | "signoff",
 text, timestamp, partial}
```

Entries are updated by `key` and ordered by `sequence`; a shown entry is never withdrawn. A reply appears block by block,
each block its own entry. A note with `note_kind: null` is the service's own (a failed reply, a client that ended).

`GET /events` sends `changed` with `{active, working, sequence}` when it opens and whenever something the state shows
changed, and a comment line as a heartbeat every 15 seconds. It stays open while On-call is off.

## A live call

Started with `call: true`. The voice loads beside the start and does not delay it; `voice.json` in On-call's folder, a
private file (mode 600) holding `{"engine": "<folder>"}`, names another engine folder than the instance's
`private/extensions/video_studio/engines/voice/pocket-tts`.

**The call's page** sends `alive` every 5 seconds, driven by the microphone's audio frames and not by a timer, which a
browser slows in a hidden tab; only from the start's answer to the first frame, while detection may still be loading,
a timer sends it, for at most two minutes. A call ends itself 20 seconds after the last one, counted from the moment Start
has it on.
On `pagehide` the page also sends `stop` with `keepalive`, so closing the tab ends the call at once.

The event stream opened with `?call=<session id>` also sends `words` with `{key, text, done}`: `text` is everything written so far of one
reply, and the entry in the state later has the same `key`. `words` raise no `changed`; the finished entry does. A new
connection gets the replies still being written; one that finished while no connection was open is only in the state.
A reply cut off (interrupted, or by Stop) becomes an entry as far as it came.
A reply that failed is also sent as `words`, in one short sentence, under the key of the note that says what went wrong.

**`speech`** takes 1 to 1000 characters and answers `Content-Type: audio/pcm` with `X-Sample-Rate: 24000`: signed 16-bit
little-endian mono, sent as it is made. Closing the request stops the work. While the voice is loading the answer waits,
at most 60 seconds. `voice_unavailable` (503) when there is no voice or it cannot say the text.
A voice that fails in the middle of a sentence breaks the answer off (the body does not end properly), so a sentence cut
short is never taken for one that was said.

**Talking over a reply.** `heard` is there when the owner began to speak before every reply written so far had been played
to its end: they talked over it, or it was still waiting, being made or written after they began. It holds the last words
they heard, at most 300 characters, or `""` when they heard none of it. The model is told in the note frame before the
words (what they last heard, or that they began before they heard the reply), and such a message never answers a
signoff's read-back. Neither does one with `unclear: true`, which stands for words that could not be made out. Words that
follow (below) are the exception: with `heard: ""` they go without that note and answer what the message before them
answers.

**Words that follow.** A message sent while the turn of an earlier one still runs, where that one counts as an answer, and
with `heard` missing or empty (and not `unclear`), is that message grown longer ("Yes." ... "Go ahead."): it answers the
read-backs the earlier one answers and no later one, and it voids those prepared since. `interrupt` with `spare_acts: true` stops nothing while an act runs or waits to begin and
answers `{stopped: false}`.

**`hold`** with `held: true` keeps notes of Ordubashy's replies and signoffs from starting a turn or going in front of
the owner's message; they are given after the reply. `speaking: true` (false when left out) says the owner is in the
middle of saying something. Both lapse 30 seconds after the last `true`, and Stop clears them.

**No act** (a change by a tool; reading is never held up) begins while the owner has said something the model has not
read, in any session: it is refused with `confirmation_required`, and the model takes the words and decides again.

**Every act in a call** also begins only once the owner has stopped: their newest
message is 1.2 s old and `speaking` is false. The act is refused with `confirmation_required` after 15 s of that, when a
newer message arrived meanwhile, and when the reply is interrupted (`/interrupt`) while it waits. Stop ends the wait
with `session_closed`. A typed session does not wait.

**A read-back stops counting**, in any session, when after `signoff_prepare` the owner spoke over a reply (`heard`), sent
words that follow or `unclear` ones, stopped the turn that prepared it (`/interrupt` without `spare_acts`), or a turn for
notes was given to the model: `signoff_confirm` refuses with `confirmation_required` until it is prepared and read back
again, and the model is told so with that message or note turn (after a Stop, with the next one). A question of the owner's
in between, answered, leaves it standing. While one stands, no turn is started for notes and none is put in front of the
owner's words, until 30 seconds after the last turn ended; one read-back holds them for at most 60 seconds after the turn
that made it.

**`times`**: each a whole number of milliseconds or null. One line in `times.jsonl` in On-call's folder.

`speech`, `alive`, `hold` and `times` answer `session_closed` when On-call is off, `speech` and `alive` also when `session`
is not the one that is on.
