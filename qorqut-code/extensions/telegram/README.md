# Telegram

The owner talks to Ordubashy in their own Telegram, and Signoffs and urgent notices come into that chat. Telegram is a
built-in extension under the extension contract ([EXTENSION-CONTRACT.md](../../docs/EXTENSION-CONTRACT.md)): this folder
holds its manifest (`extension.yaml`), its plugin part (`plugin/`), its code (`code/qorqut_telegram`) and its tests. It
ships in every download and stays dormant until it is set up: no token is read, no thread starts and nothing is requested.

## What it does

- The bridge, one service that runs only while Telegram is ready and switched on for an agent: the long poll of the bot,
  the Signoff posts and their reactions and replies, the urgent notices, the cleanup of the messages it must remove, and
  the local program gateway.
- `telegram_send`, `telegram_send_file`, `telegram_history` and `telegram_delivery_get` are the exact configured
  Ordubashy's own. Nothing is sent until a send's intent is committed, and a send whose outcome stayed unknown is never
  retried by itself.
- `telegram_notify` posts an urgent event for trusted workers and local programs only. An agent notifies through its own
  chat.
- The owner's messages are canonical owner input, an owner reminder reaches them through the extension's one owner
  transport, and the replies Ordubashy sent them become reply cards of the attention queue. All three count only while
  Telegram is ready, and every input stored earlier stays readable.
- The owner's own operations — the status, the receipts and `telegram_notify` — are served at
  `/api/root/extensions/telegram/<operation>`, behind the host's existing owner and origin checks. Agentic supplies the
  reply guidance of `telegram_send` from its own source library, and the retired optional role texts stay there for the
  history check.

## Setting up

The owner asks Ordubashy, who makes a bot for them with @BotFather and hands its token in with `telegram_setup`; the owner
can also paste the token into the card's field. Qorqbot checks the token with `getMe` and saves it, shows the link
`https://t.me/<bot>?start=<code>` on the card, and the owner opens it on the device that has Telegram and presses Start.
That finishes the pairing: the owner's user id and their private chat with the bot are saved and the status is ready. A
code runs out after fifteen minutes and the status goes back to not set up; the token stays. Disconnect stops the bridge and
moves the token and the configuration into a `disconnected-<time>` folder of the private folder, so nothing is deleted and
a later set-up starts clean.

The token is held in memory only: it is never echoed in a result, a note, a plan, a record or a log line. The pairing link
is shown to the owner's card and to Ordubashy's own tool, so he can pass it on; it reaches nothing else.

## Files the owner sends

A photo, document, audio file or voice note the owner sends to Ordubashy's chat is downloaded to Ordubashy's workspace at
`downloads/telegram/<chat id>/<file>`, up to 20 MB per file (Telegram's own limit for a bot). A voice note or an audio file
is also transcribed when the owner's OpenRouter connection is ready, and the transcript is saved beside it; a voice note's
audio itself is not kept. A caption is passed on with the file. Videos, stickers and other attachments are not downloaded,
and nothing is downloaded or transcribed for a secret request or outside Ordubashy's chat.

## What it sends to outside services

Only the Telegram bot API, and only while Telegram is ready and switched on: `getMe` and a few sends during a set-up, then
the long poll, the messages, the edits and the deletions. Nothing else is sent anywhere.

## What it stores

Everything private is in the installation's folder `private/extensions/telegram/`: `config.json` (the binding: bot,
installation, both owners, the three chats and their agents, the activation time and the program gateway) and `bot.token`
(mode 0600). The bridge's own working files stay in `<instance>/extensions/telegram/`: the secret spool, the outbound
media and the poller lock. Its conversation, receipts, Signoff posts and cleanup records are in the installation's store.
Uninstalling or removing the extension keeps all of it.

## Installations made before the contract

The launcher and the service's own start carry an older installation over once, while its selection still names the old
Telegram factory (`qorqut.bootstrap.telegram_carry_over`): the old configuration and its token file are copied into
`private/extensions/telegram/` as `config.json` and `bot.token`, checked against the same binding fingerprint, and the old
selection entry is taken out last. Nothing old is deleted, and the gateway's socket path is kept exactly. A store made
before the contract keeps Telegram's tables as frozen storage until the one-time adoption
(`python -m qorqut.migration.telegram_tables`) records them; see [the bridge guide](../../docs/TELEGRAM-OWNER-BRIDGE.md).
