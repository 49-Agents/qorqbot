# Expert agents: the HTTP surface the screen is built against

Owner-only, like the file viewer: the dashboard's own identity, and any `Authorization` header is refused. Everything is
under `/api/root/expert-agents/`. Answers are `Cache-Control: private, no-store`; refusals carry the product's usual
`{status: "error", error: {code, message}}` envelope and its status (`not_found` 404, `validation_error` 422,
`idempotency_conflict` 409, `payload_too_large` 413, `file_unavailable` 503). While the service stops or a backup has
paused writes, every `POST` is refused with the retryable `maintenance`, and nothing of it was done.

A **row** is the session's entry, as the store returns it. Qorqbot's own sessions live in `index.json`:
`{id, uuid, class, name, name_by, summary, state, archived, provider, model, effort, conversation_id, created_at,
updated_at, last_reply_at, seen_at}`.

A conversation that a Claude Code or Codex client started in `<operations>/expert-agents` or any folder below it is a
row of the same list, kept in `found.json` beside the index: `{id, uuid, client, conversation_id, home, default_home,
path, cwd, class, group, name, title, first_message, state, archived, model, effort, created_at, updated_at,
last_active_at, last_reply_at, seen_at}`. Its `client` is `claude` or `codex` and its `cwd` is the folder it ran in;
`class` is the class whose work folder holds it (null for the main folder) and `group` the class the owner moved it to;
`name` is only ever the owner's. A found row whose transcript file is gone leaves the list and stays in the file.

Every row of `GET /sessions` also carries what the grouped list draws:

```
origin: "own"|"found", group: <class id>|null, display_name, folder, active_at, movable: bool,
elsewhere: null|{app: "claude-app"|"terminal", busy: bool}
```

`group` is the class id its group is drawn from (an own session's `class`, a found conversation's `class` or the class
the owner moved it to; `null` for the group of everything else). `display_name` is the owner's name, else the client's
title or the name it gave itself, else the first thing a person typed in it, else `Untitled`. `folder` is the work
folder relative to the operations root (an own session's is `expert-agents/work/<class>/<id>`, a found conversation's is
the folder it ran in, `expert-agents` for the main one). `active_at` is the newest of `last_active_at`, `last_reply_at`
and `created_at`. `movable` is true only for a found conversation that sits in no class folder. `elsewhere` is the other
client that holds the conversation now — never a pid — and `null` for an own session, for a conversation Qorqbot's own
host holds, and for one nobody does. Finding a conversation never makes it unread: `unread` stays the result of
`last_reply_at`, which only a Qorqbot host's finished turn sets.

An **entry** is one message of the conversation, read from the client's own transcript:

```
{key, kind: "message", speaker: "user"|"agent"|"notice", text, timestamp, position, identity, partial}
```

`key` is a stable opaque id (the shared view's entry key); `position` is the record's byte offset in the transcript and
is not for sorting; `partial` is `false` on the reply that ends a turn, `true` on a mid-work line, and `null` where the
transcript says nothing about it. The controller maps the entry onto the shared chat view's presentation fields
(`key`, `speaker`, `text`, `timestamp`, `partial`, `position`).

## Session routes

| Method and path | Body | Answer |
|---|---|---|
| `GET /classes` | | `{classes: [{id, title, description}], refused: [{folder, reason}], providers: [{id, name, ready}], default_provider}` |
| `GET /sessions` | | `{sessions: [row + {unread, open, turn_running, origin, group, display_name, folder, active_at, movable, elsewhere}], groups: [{id, title}]}`, archived left out, newest `updated_at` first |
| `POST /sessions` | `{class, provider?, name?}` | the presented row (the fields of a `GET /sessions` row) |
| `POST /sessions/<id>` | `{name?, state?, group?}` | the presented row |
| `POST /sessions/<id>/archive` | | the presented row, after its host is closed |
| `POST /sessions/<id>/seen` | | the presented row |

`unread` is the attention dot (`last_reply_at` later than `seen_at`); `open` and `turn_running` are what the runtime
reports about the session's host now. `provider` is `claude` or `codex`; left out of `POST /sessions`, it is
`default_provider`. `state` in `POST /sessions/<id>` is one of `open, working, blocked, waiting, done, cancelled`.

`groups` is the classes this installation loaded, in the loader's order: the list is grouped in that order, and a group
with no session still has its header. `group` in `POST /sessions/<id>` moves a found conversation to a class of the
owner's choice: `group` is a loaded class id, or `null` to put it back among the ungrouped ones. Only a found
conversation whose `class` is null may be moved (`validation_error` for any other row, and for a class that is not
loaded).

## Chat routes

| Method and path | Body | Answer |
|---|---|---|
| `GET /sessions/<id>/chat?limit=` | | `{session, state, provider, conversation_id, working, entries, older}` |
| `GET /sessions/<id>/chat/history?before=&limit=` | | `{entries, older}` |
| `GET /sessions/<id>/chat/events` | | server-sent events: `changed` |
| `POST /sessions/<id>/chat/messages` | `{text, idempotency_key}` | the chat state plus `{message_uuid, created}` |
| `POST /sessions/<id>/chat/interrupt` | | `{stopped, working}` |
| `POST /sessions/<id>/chat/attachments` | raw bytes, headers `X-File-Name`, `Idempotency-Key` | `{name, size, path, url, reference}` |
| Model pill: read | `GET /sessions/<id>/chat/options` | `{client, model, effort, default_model, default_effort, applied}` |
| Model pill: write | `POST /sessions/<id>/chat/options` `{model?, effort?}` | the same view, with `applied` |
| The client's own models | `GET /sessions/<id>/chat/models` | `{client, models, current}` |

- `session` is the row with the extras of `GET /sessions`; `state` is `live` when a host is open and `offline`
  otherwise; `working` is a turn running, or the other client answering a conversation found on disk; `conversation_id`
  is the client's own conversation id (`null` before the first open). `limit` defaults to 30 and is capped at 100.
- A conversation found on disk is read from its own transcript file while no Qorqbot host has recorded one, so it is
  shown live while another client holds it; the event stream follows that same file.
- `entries` are in conversation order and never split a record; `older` is the cursor to send back as `before` for the
  page before them, or `null` when they reach the start of the conversation. A read never starts, resumes or stops
  anything.
- The event stream says only that something changed: one `event: changed` with
  `data {kind, state, working, session_state, updated_at, unread, transcript: {exists, size, mtime}}` whenever the row,
  the host or the transcript moved, and `: heartbeat` every 15 s. It has no cursor to replay; the page re-reads
  `GET .../chat` on an event.
- A message opens the session when it has none and then sends it. `idempotency_key` is 8-120 characters; the same key
  in the same session names the same message (`message_uuid`), so a retry is not sent twice. `created` says this call
  opened the session. Refusals of the open (`cli_unavailable`, `resume_failed`, `open_timeout`, …) reach the page with
  their own code.
- A conversation held by another client is read from that client's own transcript and, in the chat state and the screen's
  rows, reads as working while that client answers it and as idle once it stops, even though it writes nothing when its
  turn ends; the chat's stream carries that client and that state. Stop is offered only for a turn this host runs.
- A conversation found on disk is taken over by the first message sent from Qorqbot. While another client is answering it
  the open is refused `busy_elsewhere` (retryable, nothing is closed); an idle one is asked to end (SIGTERM to that exact
  process, never SIGKILL and never a process group), and one that has not gone after ten seconds is refused
  `still_open_elsewhere` (retryable). Both refusals carry `details.app`: `claude-app` or `terminal`, the client that holds
  the conversation, so the page can name it. Only the client that writes the conversation's own file is that client (a
  process that merely reads it, an editor or this service, is not), and a Codex program serving several conversations is
  never signalled: it is refused `still_open_elsewhere` as well. The host then starts on the same conversation, in the
  folder it ran in and with its configuration home. A conversation whose transcript is gone is refused `resume_failed`:
  a found conversation is never started fresh. The page sends the same message again with the same key while it waits.
- An attachment is one file per request, at most 25 MB, saved as `work/<class>/<id>/uploads/<file name>` in an own
  session's work folder, and as `expert-agents/uploads/<id>/<file name>` for a conversation found on disk (nothing is
  written into the folder that conversation runs in). `path` is absolute (what the model reads), `url` is the dashboard
  viewer link, and `reference` is the Markdown link the composer appends to the message. The same key with the same
  bytes reuses the saved file; the same name with other bytes is `idempotency_conflict`.

## The model and effort (the composer's pill)

The same three routes the agent chat's model pill reads (`native_chat/launch_options.py`), and the same answers:

- `client` is the session's own client (`claude` or `codex`), fixed at creation and never changed by these routes:
  only `model` and `effort` are the owner's to change here. The client is changed for an agent in Settings, and for an
  expert session not at all: a session of the other client is a new session.
- `model` and `effort` are what is stored on the session's row (`null` = not set); `default_model` and
  `default_effort` are what a session of this client starts with for a field that is not stored: Ordubashy's role
  defaults, and, for a conversation found on disk with no model of its own, the model its transcript used last (the
  same rule the start uses; `current.model` in the models answer names it too). `applied` says whether a value set by
  this call reached the session's open host at once (`false` on every read, and when nothing was set or the host is
  closed).
- `POST` takes `model` and/or `effort`, each text or `null` to clear it (an emptied box clears it too), validated as
  the agent chat's route validates them (`managed_runtime/options.py`): `validation_error` for anything else. A model of
  the other client is refused `validation_error` with a plain sentence (`managed_runtime/models.py`). The row keeps the
  change; while the session's host is open, a value that was set is handed to it at once (the host's `model` command),
  so it applies from the next message. A cleared value, and any value while the host is closed, applies from the next
  start (an open starts on the row's own values).
- `models` is the client's own list (`managed_runtime/model_catalog.py`): `models` is `[]` and `current` all `null`
  when the client could not be asked. Nothing here starts or resumes a host, and neither route changes the client.