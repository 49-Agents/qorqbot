# Optional extensions

This page describes how extensions are loaded today. How every extension is to look and behave, and what is still to
build for that, is in [EXTENSION-CONTRACT.md](EXTENSION-CONTRACT.md).

The core host starts and serves with no extension. WhatsApp and the Google
connection (`google`: Gmail under the built-in email engine, and Google Calendar) are built into every download and stay dormant until the owner
asks Ordubashy to set them up (or uses Settings > Connections). Slack is built in and set up by Ordubashy in the agent
browser; it is a contract extension (see the last bullet), so the owner can also type its two keys on its Settings >
Connections card, which can disconnect it. Fastmail is built in as well (`fastmail`: Fastmail mail under the built-in email engine, and the
Fastmail calendar); the owner makes one API token in Fastmail and Ordubashy hands it in. Telegram is built in too
(`telegram`): Ordubashy makes a bot with @BotFather and hands in its token, the owner opens the pairing link the card shows
and presses Start, and Signoffs and urgent notices come into that same chat. Paper remains outside the publication
repository.
treg, OpenRouter, Slack, WhatsApp, iMessage, Google, Fastmail and Telegram are under the [contract](EXTENSION-CONTRACT.md): each is one built-in folder that Qorqbot finds at
start, not a distribution to select (see the last bullet). Installed distributions are selected once by the trusted
installation configuration, for example:

```json
"extensions": [{"factory": "qorqut_paper.extension:create", "config": {}}]
```

- **Selection** is read once from the trusted installation configuration (`qorqut.extensions.installed_selection`), never from a
  request, agent, role package or environment variable. A listed factory that is not installed is a startup error.
- **Composition**: each extension returns an immutable `Extension` declaration (storage, catalog entries, history
  classifications, workspace types, item kinds, source handlers, calendar providers, mail accounts and mail arrival sources for the built-in email engine, note derivations, native MCP connections, package validators,
  error statuses, operation guards, selected capability grants, policy rules, Signoff outcome/visibility callbacks, managed guidance, routes, assets, lifecycle services). Core merges them in id order and rejects collisions with
  core names, with each other and with the reserved route namespaces. `install(runtime)` runs once on the still-open registry.
  A registration only adds: a package validator for a plugin core validates, an inbox source keyed like a core table or source, or
  a typed reference named like a core item kind is refused before anything is installed. An ASGI route needs an inspectable absolute
  `path` (a fixed path, a parameterized path that reserves its static prefix, or a route declaring `prefix = True`); it may not
  overlap core's API, MCP, health, static and asset namespaces or pages, or another extension's route, and its frame rules must
  lie inside its own routes.
- **Store**: an extension's tables come from its storage contribution and are part of the store fingerprint. A store is prepared
  offline for one selection (`initialize_empty_target`, used by `python -m qorqut.bootstrap.initialize --extensions-config`, see [Installation](INSTALLATION.md)), the runtime never migrates, and a store prepared for a different
  selection is refused when serving: the opened store's extension owners, ordered DDL, table specifications, immutable columns and
  required table / lifecycle metadata must equal the selected extensions' own storage, not only carry the same owner names.
- **Distributions**: each connector declares its compatible host version and its own optional dependencies.
- **Lifecycle**: an extension's services join the start/stop order at the existing core anchors they name and are required recovery writers while selected.
- **Mail engine seams**: every installation runs the built-in email engine (service `mail_engine`, a child process; see
  [Installation](INSTALLATION.md)). Both its services belong to the built-in extension `mail`, which runs whenever it is installed
  (`runs: always` in its manifest) and whose private folder holds the engine's files. `Extension.mail_accounts()` returns the mail accounts the engine should hold, as plain dicts
  (`kind` `gmail`, `address`, `client_id`, `client_secret`, `refresh_token`; `account_id` optional; or `kind` `fastmail`, `account_id`,
  `api_token`); the host asks after every
  engine start and every minute for accounts the engine lost, reading the current connection each time (the engine keeps the
  credentials in memory only; a failing extension is skipped and named in the log). `Extension.mail_arrival_sources()` returns
  objects with a lowercase `name` (not `mail_engine`, which is the built-in engine's) and `arrivals(after, limit)` returning
  `{"items": [...], "latest": int | None}`; the service `mail_arrivals` looks at every source once a minute and, at most
  every 10 minutes in total across all sources and mailboxes, writes ONE merged inbox note for the configured Global Ordubashy
  only (a line per mailbox with its count, sender and subject for 20 mails at most, never a body); until the 10 minutes are up
  the mail keeps collecting at its source. `latest` None means "not supported or nothing to say": the cursor stays. Declaring
  a source contacts nothing.
- **Visibility**: `GET /api/root/extensions` lists the selected extensions that ship pane assets; assets are served beneath
  `/extensions/<id>/assets/`. An absent extension yields ordinary not-found responses and no tables, tools or workers.
- **Fastmail**: the built-in extension folder `qorqut-code/extensions/fastmail/` (extension id `fastmail`) is under the
  [extension contract](EXTENSION-CONTRACT.md) and needs the built-in email engine's package (`requires.extensions`). Nothing selects it
  and its factory, `qorqut_fastmail.extension:create`, takes no configuration; an older installation that still names it in the
  selection (with the address and token file of an engine it ran itself) has the entry taken out when it starts
  (`qorqut.bootstrap.fastmail_carry_over`) and starts not set up, as no secret can be carried. Set-up is the generic key set-up of
  one secret value, the Fastmail API token, which the owner types on its card or Ordubashy hands in; the check reads Fastmail's
  JMAP session and keeps `connection.json` (the address and the JMAP account) beside the token. Once ready it hands the account to
  the built-in email engine through `mail_accounts()` (`kind` `fastmail`, `account_id`, `api_token`; the id is `f` and the first
  16 hex characters of SHA-256 of the JMAP account id) and registers the twenty `fastmail_*` account operations (Global scope, the
  `manage_fastmail` grant; they speak to the engine's `/accounts/<id>` routes), one durable mutation program and the `fastmail`
  CalDAV connection type for the generic `calendar_*` operations (a `CalendarProvider`; the login stays in the owner's
  `calendar.json`, and a connection type no ready extension supplies is `provider_unavailable`). It owns no table, so the store
  fingerprint is the same with or without it. New mail comes from the engine's own arrival list. See
  [Email ownership](EMAIL-OWNERSHIP.md) and its [README](../extensions/fastmail/README.md).
- **Google connection**: the built-in extension folder `extensions/google/` (extension id `google`) is under the
  [extension contract](EXTENSION-CONTRACT.md): nothing selects it, Qorqbot finds it at every start, and it stays dormant until the
  owner has set up their own Google key with Ordubashy. Its factory, `qorqut_google.extension:create`, takes no configuration; an
  older installation that still names it, or the retired Google Calendar extension, in the selection has the entry taken out when
  it starts (`qorqut.bootstrap.google_carry_over`). Once ready it hands the connected Gmail account to the built-in email engine
  through `mail_accounts()` and gives the seventeen `google_gmail_*` tools (they were `gmail_*`; an older name still reaches its tool
  where it is stored, `qorqut/retired_operations.py`); it contacts no Google service when found. It also supplies the `google`
  calendar connection type to the `calendar_*` operations: the connection `google` exists while Google is connected, and a
  `calendar.json` entry with its own OAuth client keeps working (the folder's `calendar-only.json` marker makes Google ready for an
  installation that has only such an entry). See [Calendar](CALENDAR.md) and its [README](../extensions/google/README.md).
- **Contract extensions**: a built-in one is a folder under `extensions/<id>/` beside the app, with `extension.yaml`,
  `plugin/` and `code/`, found at start by `qorqut.extension_registry`; none of it is named in `config/extensions.json`
  and no wheel is built for its code. treg is the first: `qorqut-code/extensions/treg/` ships in every download, its
  `code/` is loaded from the folder, and its card and key set-up are Qorqbot's. See its
  [README](../extensions/treg/README.md). OpenRouter is the second: `qorqut-code/extensions/openrouter/` keeps the owner's
  own OpenRouter key for voice input in Chat. It gives the Global read `openrouter_status` for Ordubashy and one owner route,
  `POST /api/root/extensions/openrouter/transcribe`; the owner signs in with OpenRouter or pastes a key on its card. See its
  [README](../extensions/openrouter/README.md). Slack is the third: `qorqut-code/extensions/slack/` gives the configured
  Ordubashy the owner's own Slack (three reads, a send that waits for the owner's Signoff, and a Socket Mode listener that
  wakes him about a direct message or a mention). Its two keys are a key set-up, and its listener runs only while Slack is
  ready and switched on for an agent. See its [README](../extensions/slack/README.md). WhatsApp is a built-in folder in the
  same way (`qorqut-code/extensions/whatsapp/`): nothing selects it, and the compiled helper program is a file of its `code/`
  package that the download builder puts there from the helper build's wheel, with no wheel installed. iMessage
  (`qorqut-code/extensions/imessage/`) reads the Messages app and sends through it, only when Qorqbot runs on a Mac, and shares
  WhatsApp's reading, privacy and set-up code. See its [README](../extensions/imessage/README.md). Telegram is a
  built-in folder as well (`qorqut-code/extensions/telegram/`): its set-up is a pairing whose one field is the bot token
  Ordubashy gets from @BotFather, with his own `telegram_setup` tool, and a new installation speaks in the one private chat
  the pairing links, which carries Ordubashy, Signoffs and urgent notices. Its nine tables are the extension's own; a store
  made while it was a host extension moves over once, offline (`python -m qorqut.migration.telegram_tables`). See its
  [README](../extensions/telegram/README.md).
- **Native connections**: an extension that provides an MCP connection names the roles it serves (`NativeConnection.roles`); the
  default role packages do not name any extension.

The declaration contract is [extensions.py](../app/qorqut/extensions.py); each package documents its own configuration in its README.
