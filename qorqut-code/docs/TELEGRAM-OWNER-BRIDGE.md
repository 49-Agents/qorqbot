# Telegram owner communication bridge

One service-owned bridge connects the owner's private Telegram conversations to Qorqut. Agents use native tools, other local
programs use a restricted socket, and the owner's replies and reactions reach the existing canonical records. This guide is the operating reference.

Telegram is a built-in extension under the [extension contract](EXTENSION-CONTRACT.md): its folder ships in every download
and nothing selects it. It is **inert until it is set up**: while it is not ready no token is read, no thread starts and
nothing is requested. Setting it up is a pairing, on its own card in Settings > Connections (see [Setting it up](#setting-it-up)).

## Setting it up

1. The owner asks Ordubashy. He makes a bot for them with @BotFather in Telegram: one name and one username. He hands the
   bot's token in with his own `telegram_setup` tool, or the owner pastes it into the card's `Bot token from @BotFather`
   field. The token is held in memory, checked with `getMe` (its numeric prefix is the bot's id, it must be a bot, and it
   must have a username) and written to `bot.token`. It is never echoed, logged, returned or put into a note.
2. The card shows the link `https://t.me/<bot>?start=<code>`: one random code, good for fifteen minutes, and the card
   reads the status again every five seconds while the pairing is open.
3. The owner opens the link on the device that has Telegram and presses Start. The set-up's own long poll sees
   `/start <code>` in a private chat from that person and writes the private configuration: the owner's user id, that chat
   under all three names, the bot, the installation, the owner principal, the dashboard origin and the activation time. The
   status turns `ready` and the card says Linked.
4. Ordubashy's tool answers with that state and the link while the pairing is open, so he can pass the link to the owner;
   the link reaches nothing else. `status` asks where the set-up stands and `cancel` stops a pairing that has not finished.
5. A code that runs out takes the status back to not set up, with the sentence that says so; the token stays, and starting
   again pairs the same bot. A configuration that cannot be read puts the set-up status at needing attention with a plain
   sentence and repairs nothing; `start` moves the unusable file into `damaged-<time>/` of the private folder first, so the
   card goes back to not set up.
6. **Disconnect**, on the card once it is linked, stops the bridge and the pairing and moves `config.json` and `bot.token`
   into `disconnected-<time>/` of the private folder. Nothing is deleted, and a later set-up starts from nothing.

Telegram is on for Ordubashy from the start (`agents.on_after_setup`); the bridge itself runs only while Telegram is ready
and in effect for an agent.

## Layout and routes

A new installation gets **one private chat**: Ordubashy's own chat with the bot. It carries all three names — Ordubashy,
Signoffs and urgent notices — and there is no group and no topic. One chat is enough because a Signoff post is matched by
the message id the bridge recorded, so a reaction or a reply on it still decides or comments. Nothing is sent to anyone
else.

The two earlier layouts still load: **one private forum supergroup with three topics**, and **three separate chats**. Topics
share the group's membership; they are not independently private rooms. A destination is the exact pair
`(chat_id, message_thread_id)` plus its logical name (and, for Ordubashy, its agent binding): everything the bridge saves,
sends, edits, deletes or routes names that pair, never the chat alone. **General (topic 1) is outside every bridge route**:
anything said there is ignored and keeps no text. Hide it during a forum set-up if that helps.

A mixture of unrelated chats and topics loads too, as long as no chat is used both ways. Converting between the layouts is
an operator edit of the private file (see [Forum topics](#forum-topics)).

**Ordubashy is the only agent with a Telegram channel**; workers never have one. A configuration that names any other
agent chat is refused, and an owner message in a topic with no bridge route is ignored with no text kept and no other agent
receiving it.

| Destination | Direction | What travels |
| --- | --- | --- |
| Ordubashy | two-way | Owner text to the Global Ordubashy agent; its `telegram_send` replies, updates and blocking requests |
| Signoffs | two-way | One actionable post per pending Signoff; 👍/👎 reactions and replies; separate non-actionable status notices |
| Urgent Notifications | out | Actionable events from trusted programs (`telegram_notify`, gateway) |

Notices and queued-input feedback stay in the chat they belong to. The bridge runs one long-poller (`getUpdates`, `message`
and `message_reaction` only) and one control thread. It never installs or removes a webhook, never creates chats, and never
ends an agent session. In managed mode, an owner message to an agent whose session is asleep opens it through the shared
input path; in Terminals mode an agent that is not running in its terminal receives nothing until it is started.

## The private folder

Everything private is in the installation's folder `private/extensions/telegram/`: `config.json` (the binding) and
`bot.token` (0700 folder, 0600 files, never a symlink), written by the set-up and read back by it. Neither file is ever
returned by an operation, a status or a log. The bridge's own working files stay where an installation always had them,
`<instance>/extensions/telegram/`: the secret spool, the outbound media and the poller lock.

Print the redacted shape of `config.json` with:

    python -m qorqut_telegram example

A candidate file, and the token it names, can be checked without starting anything:

    python -m qorqut_telegram validate --config /path/to/config.json

| Field | Meaning |
| --- | --- |
| `version` | Always `1` |
| `enabled` | `true` once the pairing is done; `false` starts no bridge |
| `bot_token_file` | Absolute path of the token file, `bot.token` beside it |
| `owner_telegram_user_id` | Exact integer user ID of the only accepted owner |
| `expected_bot_id` | Exact integer bot ID; `getMe` must match |
| `expected_installation_id` | Canonical lowercase UUID of this installation. Required when `enabled` is true; never detected |
| `expected_owner_principal_id` | Canonical lowercase UUID of the Qorqut installation owner (a human principal). Required when `enabled` is true; never detected |
| `dashboard_origin` | Origin used for dashboard links in posts |
| `chats` | Keys `ordubashy`, `signoffs`, `urgent` (exactly these; any other key is refused), each `{chat_id, type}` (`private`, `group`, `supergroup`, or `channel` for `urgent` only). `ordubashy` also carries the Global Ordubashy agent's `agent_id`; no other chat may. A new installation writes the owner's own private chat for all three; a forum layout writes `{chat_id, type: "supergroup", message_thread_id}` with the one group's ID and its own topic ID; an older one its three separate chats |
| `chats.*.message_thread_id` | Optional, for a forum topic only: the exact integer topic ID (greater than 1; General's ID, 1, is refused) and only with `type: "supergroup"`. A boolean, string, zero, negative, 1 or an explicit `null` is rejected. Absent means a whole-chat destination |
| `activation_at` | RFC 3339 instant with a UTC offset. Earlier messages, reactions, and notifications are ignored |
| `program_gateway` | Optional `{enabled, socket_path, producers[{producer_id, secret_sha256, peer_uid?, enabled?}]}`; a producer with `"enabled": false` is refused at the socket and its queued sends are cancelled. A new installation writes it off with no socket and no producer |

Validation rejects duplicate keys, non-integer IDs, duplicate chats, duplicate `(chat_id, message_thread_id)` pairs or agent
bindings, a whole-chat binding that shares its chat with any other binding (except the owner's own private chat carrying all
three names), a topic on anything but a supergroup, and secret files that are group or world readable. At enabled startup
the bridge verifies `getMe`, each **distinct** chat's type and privacy (no public username), the owner's membership, and the
bot's administrator rights (post messages in a channel, delete messages in a group). A group that carries topics is
verified once for all of them, and must also report `is_forum: true`. It also checks the registered installation owner and
that the bound agent is an active Global agent holding the exact Ordubashy role. A changed owner, bot, agent or topic
binding fails closed and never retargets queued work. Each receipt stores the configuration generation and its exact
destination.

`validate` reads the token file only to check its shape and never echoes it. No command writes the live configuration.

### Forum topics

**Setup (by hand, outside the bridge).** This is the older layout, and it is still supported; a new
installation needs none of it, because its pairing writes the owner's one private chat. Create one private supergroup with
only the owner and the bot, enable topics, create the three topics, make the bot an administrator with the right to delete
messages, and write the group's ID and each topic's numeric ID into the private file in place of the owner's chat (an
operator edit, with the service stopped). Runtime needs no right to manage topics. Bot administrator status also delivers
ordinary owner messages and `message_reaction` updates without any change to the bot's privacy mode. The bridge creates,
renames, closes and deletes no topics (there is no tool for it, and `deleteForumTopic` is never used), and renaming a topic
in Telegram changes nothing: the numeric ID is the binding.

**What startup can and cannot prove.** The Bot API has no `getForumTopic` or topic listing, so startup **cannot prove that an
individual topic ID exists**, is open, or is the topic you meant; it proves the group is a private forum with the right
members and rights. A wrong, closed or deleted topic ID shows up only when a send is refused or its response does not name
the topic (below), so each route is checked once during live acceptance. Do not read a clean startup as proof that all three
topics are right.

**Destination rules.**

- *Inbound* messages route by their own validated `message_thread_id` and `is_topic_message`, never by chat alone. General,
  an unbound topic, an unconfigured chat and a message with malformed topic fields (for example a string ID, or a topic
  marker with no ID) are ignored, keep only a reason and never fall back to another topic. The automatic reply to a topic's
  own creation message that Telegram attaches to ordinary topic messages is not treated as a reply.
- A reply whose saved parent is at a different destination is refused unread, with one short notice in the topic it was sent
  in. The parent supplies no excerpt, request context or Signoff authority, and the reply cannot reach another agent. A reply
  to a message the bridge has no record of keeps the earlier ordinary-message behavior.
- *Reactions* carry no topic. They are resolved through the bridge's own stored message and accepted only for a known Signoff
  post at exactly the current Signoffs destination; a reaction on any other topic's message decides nothing and says nothing.
- *Sends* name `message_thread_id` explicitly (text and documents), and a response that does not name the intended chat and
  topic is **uncertain**: it may have landed in General or elsewhere, so it is never resent automatically. Resolve it like any
  uncertain send (below). Whole-chat sends keep their existing contract.
- *Edits, replies and deletions* require the target's saved destination to equal the currently configured destination of its
  logical name. An urgent event whose post sits at a different destination than the current Urgent topic is posted afresh, never
  edited there.
- *History, pending requests and secret requests* are per destination: `telegram_history` and request lookups filter by logical
  name, chat, topic and agent, and each topic can have its own outstanding secret request.

**Converting from separate chats, or moving a topic.** Edit the private file (new `chat_id`s and `message_thread_id`s) and let
the bridge verify it. The change is a **new generation** whose effective time is the next whole UTC second, exactly like a
repin, and the cursor and original `activation_at` carry over. Only the IDs matter: the fingerprint is unchanged for a
configuration with no topics, so upgrading the code alone resets no generation. Then:

- queued sends, stored updates, saved intents and queued agent input of the old layout are closed (`binding_changed`),
  never retargeted or sent to the new destination;
- a pending blocking request at a destination that is no longer the configured one is cancelled (its record, text and times
  are kept) so it cannot block the new destination;
- old Signoff posts are retired as `chat_changed`, nothing said at the old destination is routed, reactions on an old post
  decide nothing, and pending Signoffs are posted again in the new Signoffs topic as a fresh generation;
- a cleanup for a message at a destination that is no longer configured **is not deleted** (nothing is sent to the old
  destination or to the new one). It is a failed cleanup (`unknown_chat`) whose `cleanup_failures` entry carries the saved
  logical chat, its saved `message_thread_id`, `still_configured: false` and a link to the original message;
- old messages keep their own destination. Nothing is backfilled, copied or moved to a topic: the old chats remain as
  historical conversations and their history is not imported.

An owner repin with every topic unchanged behaves as described in the next section.

### The pinned installation and Qorqut owner

Two identities are pinned, so that no update, reply, decision or agent input is ever attributed to whoever happens to be
the owner *now*:

- **Installation.** `expected_installation_id` must equal the authoritative installation record. It is saved on first
  activation and never changes for that state. A different value (a typo, or a restored database from another installation)
  is refused as `installation_binding_mismatch`; it is not a repin and never adopts this state's cursor, receipts or history.
  Another installation needs its own separately configured fresh state.
- **Qorqut owner.** `expected_owner_principal_id` must equal the active human installation owner. At first activation both
  values are matched against the authoritative records and saved as the pin. On every later start *and on every use* (a poll,
  a send, a deletion, a delivery to an agent, a Signoff decision, an agent tool) the pin is read against the installation record
  again. The same file with a different database owner is `owner_binding_mismatch`. The bridge never adopts a new owner by
  itself, on restart or otherwise.

**On a mismatch the bridge fails closed.** There is no polling or ingestion, no tool or gateway send, no outbox effect, no
Telegram deletion, no direct input to an agent and no Signoff decision, and agent tools (including `telegram_history`) return
`owner_binding_mismatch`. Local spool expiry and orphan cleanup, and body-free `telegram_status` (`binding.state`, health
component `binding`), keep running. Status only reports; it repairs nothing. Effects already on the wire cannot be recalled:
their receipts keep the identity they were bound to and never authorize anything under another one, and a decision that was
committed before the change keeps its canonical attribution.

**Repinning is a file edit by the trusted operator, nothing else** (no HTTP operation or CLI writes it). Discover the
authoritative identifiers without touching the token: the owner principal is `data.principal_id` of `GET /api/session` on the
dashboard origin (`data.is_installation_owner` is `true` for the installation owner), and the installation ID is the
`installation_id` of the `installation` record, which the operator can read on the dashboard host with a read-only
`sqlite3 -readonly <state database> "SELECT installation_id, owner_principal_id FROM installation"`. Neither is a credential.
Then edit `expected_owner_principal_id` (and `owner_telegram_user_id`, chats or agents if they also changed) in
`private/extensions/telegram/config.json`. Once the file validates against the authoritative owner the bridge starts a
**new generation**:

- its **binding-effective time** is the next whole UTC second after the reconfiguration. A Telegram update whose `sent_at` is
  earlier can never gain the new generation's authority, even when it is fetched only afterwards (Telegram dates have second
  precision, so the reconfiguration second itself is excluded too). Only its metadata and a reason are kept, never its text;
- the poll cursor and the original `activation_at` carry over; the effective time is an additional cutoff, not a reset;
- every older queued send, edit, stored update, saved decision intent and agent input keeps the
  identity and generation it was accepted under and is closed (`binding_changed`), never upgraded, retargeted or
  reattributed. What was saved earlier keeps its original attribution.

Unchanged restarts and unrelated settings (for example `dashboard_origin`) never change the generation or the effective time.

**Outstanding Signoff posts across a repin.** A Signoff post that is still active is an open question,
not queued authority, so a repin does not retire or re-post it, provided its Telegram chat is still the configured Signoffs
chat and its canonical proposal mapping is still exact and current. A fresh 👍/👎 or reply from the newly configured owner,
dated after the new generation's effective time, can answer it under that owner's current canonical permissions (an owner
without the scope gets the usual refusal notice); the decision is frozen under the new generation and owner. Anything
accepted earlier (stored updates, saved intents, held replies, queued inputs) stays fenced under its own identity. If the
**Signoffs chat itself** is changed in the file, posts of the old chat are not inherited: they are retired as `chat_changed`
without any Telegram call in the old chat (its cleanup job is reported as `unknown_chat` with its message link, for manual
deletion), nothing said there is routed, and the pending Signoffs are published again in the new chat as a fresh generation.

A post carried across a repin belongs to a delivery of the previous owner, which the newly pinned owner cannot see. It is kept
while that delivery is undismissed, notifications are still on, the Signoff is not snoozed and its proposal mapping is unchanged;
snoozing, clearing notifications, resolution, supersession and a replacement by the new owner's own next reminder or summary end it
as usual. Telegram stops allowing deletion after 48 hours and nothing of the new owner can refresh it, so it ends at its 24-hour
refresh time as `owner_changed` (deleted), and the new owner's next delivery publishes a fresh generation.

## Native operations

Agents call these through MCP. Identity always comes from the authenticated context. There are no chat, token, agent,
file-path, or parse-mode arguments.

    telegram_send {"text": "Deploy finished; nothing else needs you.", "purpose": "update"}
    telegram_send {"text": "Please reply with the SMS code Google just sent.", "purpose": "blocking_input",
                   "request_key": "google-login", "reason": "Signing in to the ads account",
                   "input_mode": "secret", "expires_in_seconds": 300}
    telegram_history {"limit": 5}
    telegram_delivery_get {"message_id": "<local message id>"}

- `telegram_send` is plain text, up to 4000 characters. `blocking_input` needs `request_key`, `reason`, and `input_mode`
  (`text`, `secret`, `screen_action`). Reusing a pending `request_key` returns the existing request; a materially
  different request conflicts. Secret requests expire within 10 minutes.
- The owner sees a blocking request as the agent's text followed by `Why it is needed`, `Expires` and one line saying how to
  answer (reply to the message; for `secret`, that Telegram chats are not end-to-end encrypted; for `screen_action`, do it
  on screen and reply "done"). The request with those lines must fit one message.
- `telegram_history` returns at most the last ten messages of the caller's own destination since activation, filtered to that
  destination's exact binding (chat name, provider chat, topic and the caller's own agent identity). A message an earlier
  binding of the same logical chat recorded for another agent or at another topic, and a message saved before topics existed,
  stays in the record but is never shown to this one.
- `telegram_delivery_get` reads the caller's own receipt states: `queued`, `dispatching`, `uncertain`, `sent`, `failed`,
  `cancelled`.

Owner-only (dashboard HTTP, never MCP):

    telegram_status {}
    telegram_delivery_resolve {"outbox_id": "<id>", "action": "mark_delivered", "provider_message_id": 812, "expected_revision": 4}
    telegram_delivery_resolve {"outbox_id": "<id>", "action": "retry", "expected_revision": 4}

One resolution names one exact delivery: the `outbox_id` of an uncertain send **or edit**, as listed in `uncertain_sends` of
`telegram_status` (`failed_sends` entries carry the same fields for inspection) and in the `deliveries` of the owner's
`telegram_delivery_get`. A message can have several deliveries (its send and later edits), so a message ID alone never selects
one. `expected_revision` is that delivery's `receipt_revision`; a receipt that changed since is refused with
`revision_conflict`, so a stale inspection can never authorize another send. `mark_delivered` for an edit needs the ID of the
Telegram message that was edited and records the confirmed text. Resolving an old receipt never authorizes obsolete content:
an edit that a newer update of its event already replaced is closed instead of sent.

Trusted registered workers and the owner may call `telegram_notify` (see below). Only the exact configured Ordubashy
agent may use the conversation tools; every other agent is refused ("no Telegram chat"), and delegated identities never
borrow its chat. `telegram_setup` is the configured Ordubashy's own too, in every status, so that he can set Telegram up
(see [Setting it up](#setting-it-up)). An explicit deny override or a revoked grant is rechecked before every send.

Offline equivalents:

    python -m qorqut_telegram status --url http://127.0.0.1:1071
    python -m qorqut_telegram resolve --url http://127.0.0.1:1071 --outbox-id ID --expected-revision R --action mark_delivered --provider-message-id N

## Urgent notifications and the local program gateway

`telegram_notify` posts to Urgent Notifications only for program failures that need action, availability or data-loss
risks, and meaningful time-sensitive changes. Each needs what happened, the impact, and the needed action. It stays quiet
for unchanged state, normal completions, routine progress, and periodic "still running" reports.

    telegram_notify {"event_key": "db-down", "title": "Database unreachable",
                     "text": "Writes fail; customers cannot log in. Fail over to the replica.",
                     "reason": "Data-loss risk", "link": "https://example.internal/runbook"}
    telegram_notify {"event_key": "db-down", "state": "resolved", "title": "Database recovered",
                     "text": "Writes succeed again.", "reason": "Recovery"}

An identical active event (same producer, `event_key`, and content) is suppressed, unless its earlier post failed or was
cancelled, because the owner never saw it. One whose send is `uncertain` stays suppressed. A changed event edits the known post. A
recovery edits it once to a `RESOLVED` update. Each transition carries a persisted event sequence: a queued original or an edit
waiting to retry is cancelled when a newer transition arrives, and dispatch rechecks the sequence, so a delayed older update never
overwrites a newer change or a recovery. A recovery for a condition that was never reported is ignored. The
first event is never rate-limited away. At most 100 urgent events per producer (the owner counts as one) may be unsent at once, and beyond that the caller receives
retryable `busy` backpressure instead of a silent drop. Never use it to duplicate an actionable Signoff.

The bridge's own Telegram outage is not an urgent event. It is visible in `telegram_status` (`state`, `health`, `outage`,
`last_error`, backlog counts) and in the service log, so a failed channel never notifies itself through that channel.

### The local program gateway

The gateway is unchanged and it is **off on a new installation**: the pairing writes `program_gateway` with `enabled: false`,
no socket path and no producer. It is kept for an installation that had it, which is why such a one still has a socket at
`~/.local/state/qorqut/telegram/notify.sock`: the carry-over keeps that path byte for byte so the programs outside Qorqbot
keep posting to it (see [Moving an older installation](#moving-an-older-installation)). It serves only while Telegram is
ready and switched on for an agent, like the rest of the bridge.

A local program calls a Unix-domain socket owned by the service (0600 in a 0700 directory, newline-delimited JSON, at most
64 KiB). Requests are authenticated by Linux peer UID (optional `peer_uid`) plus a per-producer secret; the secret maps to
the stable producer ID, and callers cannot choose a producer or target.

    python -m qorqut_telegram enroll --producer-id backup-monitor --secret-file ~/.config/qorqut/telegram/backup-monitor.secret

`enroll` writes a new random secret to its own 0600 file, never overwriting one, and prints the object to add to
`program_gateway.producers` (it holds only the SHA-256). Then send events without putting the secret in argv:

    python -m qorqut_telegram notify --socket /path/to/notify.sock \
        --secret-file ~/.config/qorqut/telegram/backup-monitor.secret --payload-file - <<'JSON'
    {"event_key": "backup-failed", "title": "Nightly backup failed", "reason": "No restorable copy since Monday",
     "text": "The 03:00 backup exited non-zero. Run the recovery guide."}
    JSON

The payload is one JSON object (`event_key`, `title`, `text`, `reason`, optional `link` and `state`) from a file or stdin, at most
64 KiB; `--event-key/--title/--reason` flags with `--text-file` remain as an alternative for scripts. The credential is only ever a file.

    from qorqut_telegram.client import notify
    notify("/path/to/notify.sock", "/path/to/producer.secret", event_key="db-down", title="Database unreachable",
           text="Writes fail. Fail over.", reason="Data-loss risk")

Internal Qorqut workers use their existing trusted WorkerProfile grants instead. Disabling (`"enabled": false`) or removing a producer, or disabling the gateway, blocks its
queued sends too: they are cancelled as `producer_revoked` before any send. There is no TCP listener and no general-purpose Telegram proxy.

## Owner messages and guarded input

Any text from the exact owner user in an agent chat is a durable canonical owner-to-agent inbox message with one shared
correlation, then a direct delivery to that agent's own session when it is safe. Forwarded text is content, never
authorization. Bots, other users, anonymous senders, edits, channel posts, and reaction counts are ignored.

Each accepted message is attributed to the pinned Qorqut owner and freezes the identity it was accepted under: installation,
owner, configuration generation and binding, and the target's registration (agent, home scope, workspace, role and runtime).
It is checked again when the delivery is loaded and inside the very transaction that commits the input, after any wait
for the session to open. A change to the installation owner, the Telegram owner, the chat-agent binding, the role or home scope, or the target's
registration fails that delivery (`binding_changed`, `target_changed`); it is never retargeted or reattributed. The canonical
inbox message stays.

Direct delivery goes through the shared input path, which verifies the agent's registered session. If the session is asleep (managed mode),
the input path opens it in the background and answers that the session is starting; the queue never waits for the open, and
its next attempt, on its own backoff, delivers the input once the session is bound. If the open fails, the input stays
queued with the open's own reason. Telegram input is idle-only: a running turn defers it and it queues. (Owner Chat alone
steers a running turn; see `v1.2/NATIVE_CHAT_CHECKPOINT.md`.) Otherwise the input stays queued, with one status notice and a
status diagnostic. Once a write may have happened, the delivery is `uncertain` and is never replayed. Once input was
attempted, the row keeps a receipt (`receipt_json`: the client, the transport and the message id; never the text).
Submission is not acknowledgement; the agent still handles the inbox event once. The other way round, an owner message whose
inbox event the agent has acknowledged before the input is typed is not typed any more: the input ends as `cancelled`
(`inbox_acknowledged`), without a notice. Listing the inbox does not count, and a sensitive input or a Signoff reply is always
typed.

Limits: text over 16 000 characters gets a clear failure and is never truncated. Photos, documents, voice, and other
media are not downloaded, and the owner gets one reply asking for text or the dashboard upload flow.

### Sensitive input

A pending `input_mode=secret` request marks every owner text in that destination as sensitive until its first response,
expiry, or cancellation (one outstanding secret request per destination; another chat's or topic's text is never sensitive
because of it, and a reply from another destination to a secret prompt is refused unread). Whether a text is sensitive is
judged by when the owner *sent* it (its Telegram date) against the request's lifetime, which keeps its closing time, never by
when the bridge read it. A text sent while a secret request was open, or in reply to a secret prompt at any time, stays
sensitive forever, however late polling is and whatever later happens to the request; if its delivery window has passed its
body is discarded and only a refusal is recorded. The first text that can still be delivered answers the request, and that
holds inside one fetched batch too: a later text of the same batch is ordinary, while one sent in the same second stays
inside, as after a commit. A Telegram date has only second precision, so the request's start is compared as the second it
falls in: a text dated in the second the request was queued is treated as sensitive even if it was sent a moment before it
(classification only; delivery still needs a pending, unexpired request, and owner and binding checks are unchanged).
Updates that are not routed (not the owner, not an agent destination or Signoffs, General or an unbound or malformed topic,
before activation or before the current binding took effect, unsupported) are stored without their text. A request whose
prompt could not be sent (it failed or was cancelled before reaching Telegram) is cancelled, so it stops governing the chat
and its key can be asked again. Secret bodies live only in short-lived 0600 spool files under the bridge's state folder
(`<instance>/extensions/telegram/spool`, outside the database, history, backups, and exports), with a TTL of at most 10
minutes. They are deleted after confirmed submission or expiry, and a crash never resurrects an expired one. Expiry and
orphan cleanup are local: a sweep runs before any Telegram verification at startup and then about every minute for as long
as the process lives, whether or not Telegram is reachable or the integration is disabled or in a binding mismatch. A
process that started disabled or with an unreadable configuration runs no control loop, so a small watch thread keeps
sweeping for as long as a still-valid file exists and then ends; an installation without one has no such thread. A
still-valid file that a queued input or an unrouted stored update owns is kept until it is routed. The canonical redacted
inbox text says the value is queued, not that it was delivered. Everything else stores a redaction marker. The known request
and reply posts are deleted after submission or expiry, within the API's limits.

Exact limits: this is limited retention, not secure erasure. Bot chats are not end-to-end encrypted. A code submitted
directly to a model client can remain in that client's transcript, which this bridge does not erase or change. Ordinary
unsolicited secrets cannot be detected, and nothing here advertises that it does. Prefer `screen_action`: the owner enters the
code in the real browser, replies "done", and the agent verifies the result. Never request a code in Signoffs or
Urgent Notifications.

## Signoffs in Telegram

The bridge reads canonical Signoff state and `SignoffNotifications`; it is not another approval engine. Each eligible
pending item (respecting owning scope, visibility, `attention.notify`, urgent/blocking, snooze, next reminder, and
supersession) gets its own post in Signoffs, bound to the exact proposal revision, payload hash, and status revision. A
truncated preview says so. There is no deep link to one proposal, so every link in a post or notice only opens the
Signoffs view of the owning workspace and is worded that way ("Open the Signoffs view"), never as the exact current record.

The bridge notices Signoff changes by **polling**: each control cycle (about a second when idle) it compares the committed
Signoff change sequence and the notification and attention markers, and a 15-minute reconciliation repairs anything missed. It
does not hook into Signoff transactions, so a change appears in Telegram on the next cycle rather than instantly. The bridge
runs only while Telegram is ready, so an installation that is not set up gets no Signoff post and no notice, exactly as one
that never had Telegram.

- 👍 approves and 👎 rejects a prepared action (👎 carries the factual note "Owner reacted 👎 in Telegram"). For an input request
  they map only for an optional-notes binary form whose two choice IDs are exactly `yes`/`no`; otherwise the bot explains
  and links the canonical form.
- Reaction updates name no topic, so a reaction is matched to the post the bridge itself stored for that message, and only when
  that post is at the current Signoffs destination. Both thumbs, removed reactions, reactions by other users or anonymous
  actors, reactions on another topic's message, and reactions on stale or unknown posts are never decisions. The first accepted canonical decision wins; duplicates reuse a deterministic idempotency key.
- A reply is always a canonical comment (or a `respond` only when free text alone satisfies the input form, which means the
  form requires no choice), then a durable handoff to the proposer through the existing inbox event and the guarded input
  path. A reply to a question that requires a choice is saved as a comment and leaves it open. Both thumbs (or an extra
  reaction) get one explanation. A reply must be inside the Signoffs destination and to a post in it; a reply pointing at another
  chat's or topic's message is refused unread and cannot decide or reach any agent. A reply to a post that is no longer current is saved as a comment and says so, with the link
  that opens the Signoffs view. An inactive proposer gets an explicit notice, never a silent reassignment to Ordubashy.
- The direct input of a reply is queued exactly like an ordinary owner message and **never expires**: an agent that is
  offline receives it, once, whenever its session is next available, however long that is. It becomes `failed` only on an
  explicit loss of authority or target (a rebinding, a changed registration) and `uncertain` after possible input; neither is
  retried or reassigned. The canonical note and inbox event stay durable throughout.
- If the proposer cannot receive the handoff when the reply is saved, the reply and the post it answered are **held**
  (`held_replies` in status) and nothing is deleted or retired for good; reconciliation finishes only once a valid handoff
  exists. A reply to a post that is no longer current is held the same way when its proposer is inactive, and its note is still
  saved as a comment. A hold made under an older binding generation ends without queuing agent input under the new one.
- Every accepted 👍/👎 or reply intent freezes the pinned owner and generation it was saved under. It is verified before its
  owner context is built and again immediately before the canonical call, and under a later generation it fails
  (`binding_changed`) without deciding anything. During an owner mismatch it stays pending and is never applied.
- A decision or reply that cannot be applied (a hard canonical failure, or an owner context that can no longer be rebuilt)
  is reported, and the post and the owner's reply stay in the chat: nothing is deleted before a confirmed save and handoff.
- Decisions, replies, snooze, cleared notify, supersession, and dashboard/API decisions retire the post and queue deletion of
  that known post and the owner's correlated reply. An ordinary reply leaves the Signoff pending, and the next due
  reminder posts a fresh generation. Hourly reminders replace the previous post.
- At 24 hours a still-pending post is refreshed with a new generation (Telegram cannot delete messages older than 48 hours).
- Approved-but-failed, conflicted, or unconfirmed executions get a separate non-actionable status notice with a link. They are
  never retried automatically.

## Delivery guarantees, status, and recovery

Every external effect commits an intent first and a receipt afterward. The Bot API has no client idempotency key, so a
timeout after a possible send is `uncertain` and is never resent automatically. Known pre-send failures and provider refusals
retry with bounded backoff (429 obeys `retry_after`). There is no exactly-once claim.

`telegram_status` reports: state (`disabled`, `starting`, `running`, `degraded`, `stopped`), health components, last poll,
activation time, configuration generation, the pin check (`binding`: `state` `matched`, `owner_binding_mismatch`,
`installation_binding_mismatch` or `binding_changed`, plus the generation and its effective time; never an identifier), outage
and last error, update backlog, outbox states, uncertain and failed sends (each with its `outbox_id`, `receipt_revision`, event
sequence, logical `chat` and `message_thread_id`), oldest queued owner input, unavailable targets, undelivered (failed or expired) direct inputs, cleanup states, and Signoff post counts (including held replies).
It never shows bodies, tokens, or provider chat identifiers (only a manual-cleanup link carries its group's number, and a topic
number is shown only where it resolves a receipt); an unavailable target is named by its registered agent ID and a reason.

- **Uncertain send or edit.** Look in the chat. If the message is there, `mark_delivered` with its exact provider message ID
  (`Forward → message link`). If it is not, `retry` (this can duplicate). Both name the delivery's `outbox_id`, take the receipt revision you inspected and apply only to an `uncertain` send or edit. A retry keeps the saved target and binding, so if the bot, owner or chat/agent binding changed since, the send fails closed again as `binding_changed`; a `failed` send is never retried by the owner, the agent sends again. Neither changes a Signoff decision.
- **Failed cleanup.** `cleanup_failures` lists the logical chat, its saved `message_thread_id`, whether that destination is
  still the configured one, a link to the original message (`https://t.me/c/<group>/<topic>/<message>` for a topic message) and
  manual instructions for each message the bridge could not delete (older than 48 hours, missing admin right, outage, or a
  destination that is no longer configured). The link is built from what was saved with the message, never from the current
  configuration.
- **Uncertain topic send.** A topic send whose response is missing or names another chat or topic is `uncertain` like any other
  possibly-delivered send: look in the topic and, if it is in the wrong place, in General; `mark_delivered` with the exact
  message ID if it is where it should be, otherwise `retry`. A retry keeps the saved destination: after a topic was reassigned
  it fails closed as `binding_changed` and the agent sends again.
- **Extended outage.** Telegram keeps pending updates for about 24 hours. The bridge reports the outage but cannot recover
  older messages. The Bot API cannot fetch arbitrary earlier history.
- **Restart.** The cursor, receipts, and unfinished intents survive. Stored unfinished updates process first (an update
  fetched under an older binding generation is discarded, never routed late), a send that was in flight becomes `uncertain`,
  and Signoff posts reconcile from canonical state. An unchanged restart keeps the generation and effective time.
- **Writer quiescence.** The bridge is included in maintenance and recovery quiescence and stops within a bounded time (35 s).

State (the poll lock, the spool and the outbound media) lives in the installation's own folder
`<instance>/extensions/telegram/`; the gateway's socket keeps the path its configuration names, which for an installation
that had the gateway is the one it always used.

## Credential rotation

1. Create the new token in @BotFather and write it to a private file. Do not paste it into a command line.
2. With the service stopped, write it to `bot.token` in the private folder (0600) and, only if the bot itself changed,
   `expected_bot_id` in `config.json`. Running `python -m qorqut_telegram validate --config
   <instance>/private/extensions/telegram/config.json` first checks the file and the token, and writes nothing.
3. Start again. A changed `expected_bot_id` fails closed for queued work, so drain or cancel it first; the cursor and
   receipts are retained.
4. Revoke the old token. To rotate a producer secret, `enroll` a new file, replace its `secret_sha256`, and remove the old
   file.

## Retention and deletion limits

- Signoff posts and short-lived authentication requests are deleted after decisions or expiry, when Telegram allows it
  (within 48 hours of the message). Edits do not reset a message's age.
- Urgent messages and ordinary conversations have no general nightly delete policy.
- The bridge deletes only messages it knows. It never sweeps unknown posts, unrelated owner messages, or a chat's history.
- Conversation history, receipts, and cleanup records stay in the authoritative database with the rest of the operational
  records. Secret bodies never do.

## Moving an older installation

An installation made before Telegram came under the contract names the old factory, `qorqut_telegram.extension:create`, in
`config/extensions.json`, and keeps its set-up in a private configuration file outside the extension's folder. Nothing
selects Telegram any more: its folder is found at every start.

**The carry-over, at the start.** The packaged launcher and the service's own start run
`python -m qorqut.bootstrap.telegram_carry_over` while that old selection entry is still there. It reads the configuration
file the old extension read: the one `--config` names, else `config/telegram.json` (the only file the last versions of the old
factory read, whatever the environment named), else the one `QORQUT_TELEGRAM_CONFIG_FILE` names. It guesses no other copy:
other copies may exist and differ, and are never read. It copies that file into `private/extensions/telegram/config.json`
with only its `bot_token_file` rewritten, and copies the token file it names into `bot.token` with the same bytes, both as
private files, read back afterwards. It then checks that the new binding fingerprint equals the old one: the same bot,
installation, owners, chats and agents. The old selection entry leaves the selection last, and only it; every other
entry stays. Nothing else is touched: the old token file, the old configuration copies and the environment line stay where
they are and become inert, and the gateway's `socket_path` is kept byte for byte, so a program outside Qorqbot keeps posting
to the same socket.

The bridge's state folder (`<instance>/extensions/telegram/`) is not moved. While the old poller still holds its lock
nothing is written at all and the next start tries again, and a configuration already in the private folder wins and is left
alone. In every other case the old entry is taken out, also when no old configuration is named or it cannot be read or saved,
because the service cannot start while it is there: a fixed line says that nothing was carried, the old files stay as they
are, and Telegram can be set up again as new once its tables are converted (below). The carry-over prints only fixed lines and always exits 0. The first start after it reads the carried
files, so the extension is ready with nothing re-entered.

**The tables, offline.** A store made while Telegram was a host extension keeps the nine `telegram_` tables in the form they
last shipped: with foreign keys to `principals` and `signoffs`, and a trigger that counts a JSON envelope with `json_each`.
The contract refuses both (rule 11), so the extension declares them again without either (`qorqut_telegram.tables`), and
an old store moves over once, **with the service stopped** and a private backup taken first:

    python -m qorqut.migration.telegram_tables inspect --instance-root INSTANCE
    python -m qorqut.migration.telegram_tables apply --instance-root INSTANCE

A downloaded Qorqbot also needs `--component app=<its app folder>` in both commands, because Telegram's code is found beside
that folder. Telegram cannot be set up on such a store before this is done, also when it was only selected and never set up.

`inspect` is read-only. It says whether the store is the predecessor of this adoption, already the target, or neither (and
what differs), and prints the row count of each of the nine tables. `apply` needs exclusive ownership of the instance,
rechecks the exact predecessor and keeps a verified private copy of the store beside it in `<instance>/extension-backups/`
as its way back. Then, in one transaction, it rebuilds the nine tables in the new shape and copies every row with its
rowid: the row count and a digest of every row (all columns, in rowid order) must be exactly what they were, and
`PRAGMA foreign_key_check` must find nothing. Any failure rolls back every statement and leaves the store as it was; a store
already at the target is a validated no-op and makes no copy. There is no backward transform: the copy is the way back. A
fresh installation needs none of this, because it gets the nine tables at its first start, dormant.

Order: carry-over, then the tables' `inspect` and `apply`, then the start.

**Rollback.** A `config.json` with `enabled: false` starts no bridge and keeps the cursor, receipts and history; set back to
`true`, the bridge resumes from the saved cursor and `activation_at` does not move, so no old message is replayed. The
private files a Disconnect or a damaged set-up puts aside are never deleted: they stay in their `disconnected-<time>/` or
`damaged-<time>/` folder, and a later set-up starts from nothing. Restoring an older store is the backup copy and nothing
else: there is no automatic restore and no destructive down-migration.

## Checking it works

1. The carry-over printed nothing, and `config/extensions.json` no longer names the old factory.
2. `inspect` found the predecessor, and `apply` reported the same row counts and digests and no foreign-key problem.
3. The start shows Telegram linked and `telegram_status` `running` with no unavailable targets, and nothing was re-entered.
4. With the owner, run an end-to-end check. That covers one agent conversation both ways in Ordubashy's chat, one Signoff
   post with a reaction and with a reply, and one urgent event and its recovery. An installation with a forum group checks
   each in its own topic (startup cannot prove a topic ID exists) and that a reaction, and a reply across topics, decide
   nothing. Do not run real decisions without the owner.
5. A new installation needs only the pairing: the token, the link and Start (see [Setting it up](#setting-it-up)), and the
   card says Linked afterwards.
