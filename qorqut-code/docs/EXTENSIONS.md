# Optional extensions

This page describes how extensions are loaded today. How every extension is to look and behave, and what is still to
build for that, is in [EXTENSION-CONTRACT.md](EXTENSION-CONTRACT.md).

The core host starts and serves with no extension. WhatsApp and the Google
connection (`google`: Gmail under the built-in email engine, and Google Calendar) are built into every download and stay dormant until the owner
asks Ordubashy to set them up (or uses Settings > Connections). Slack is built in the same way and set up by Ordubashy in
the agent browser; its Settings > Connections card shows the workspace and can disconnect it. Fastmail and
Telegram are separate optional installations. Paper and content creation remain outside the publication repository.
treg is the first extension under the [contract](EXTENSION-CONTRACT.md): it is one built-in folder that Qorqbot finds at
start, not a distribution to select (see the last bullet). Installed distributions are selected once by the trusted
installation configuration, for example:

```json
"extensions": [{"factory": "qorqut_fastmail.extension:create",
                "config": {"engine_url": "http://127.0.0.1:8787", "admin_token_file": "/absolute/private/engine-admin-token"}}]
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
  [Installation](INSTALLATION.md)). `Extension.mail_accounts()` returns the mail accounts the engine should hold, as plain dicts
  (`kind` `gmail`, `address`, `client_id`, `client_secret`, `refresh_token`; `account_id` optional); the host asks after every
  engine start and every minute for accounts the engine lost, reading the current connection each time (the engine keeps the
  credentials in memory only; a failing extension is skipped and named in the log). `Extension.mail_arrival_sources()` returns
  objects with a lowercase `name` (not `mail_engine`, which is the built-in engine's) and `arrivals(after, limit)` returning
  `{"items": [...], "latest": int | None}`; the host's service `mail_arrivals` looks at every source once a minute and, at most
  every 10 minutes in total across all sources and mailboxes, writes ONE merged inbox note for the configured Global Ordubashy
  only (a line per mailbox with its count, sender and subject for 20 mails at most, never a body); until the 10 minutes are up
  the mail keeps collecting at its source. `latest` None means "not supported or nothing to say": the cursor stays. Declaring
  a source contacts nothing.
- **Visibility**: `GET /api/root/extensions` lists the selected extensions that ship pane assets; assets are served beneath
  `/extensions/<id>/assets/`. An absent extension yields ordinary not-found responses and no tables, tools or workers.
- **Fastmail provider**: `qorqut_fastmail.extension:create` registers the `fastmail_*` account operations (Global scope, the
  `manage_fastmail` grant), one durable mutation program and the `fastmail` CalDAV connection type for the generic
  `calendar_*` operations (a `CalendarProvider`; core ships no calendar adapter, so a connection type no selected extension
  supplies is `provider_unavailable`). It owns no
  table, so the store fingerprint is the same with or without it. Other extensions find it by id through `runtime.extensions`
  (Paper's explicit sender-route compatibility does). Without it those paths report `provider_unavailable`. See
  [Email ownership](EMAIL-OWNERSHIP.md).
- **Google connection**: `qorqut_google.extension:create` (extension id `google`; source in `extensions/google/` of this
  repository) is shipped and selected in every installation, like WhatsApp, and stays dormant until the owner has set up their
  own Google key with Ordubashy. It hands the connected Gmail account to the built-in email engine through `mail_accounts()` and
  adds the Gmail tools; it contacts no Google service when selected. It also supplies the `google` calendar connection type to the
  `calendar_*` operations: the connection `google` exists while Google is connected, and a `calendar.json` entry with its own OAuth
  client keeps working. See [Calendar](CALENDAR.md) and its [README](../extensions/google/README.md).
- **OpenRouter**: `qorqut_openrouter.extension:create` (extension id `openrouter`; source in `extensions/openrouter/` of this
  repository) keeps the owner's own OpenRouter key and uses it for voice input in Chat. It adds the Global read
  `openrouter_status` for Ordubashy and three owner routes under `/api/root/extensions/openrouter/` (`key`, `connect`,
  `transcribe`). It reads no key and contacts nothing when selected, and it owns no table or worker. See its
  [README](../extensions/openrouter/README.md).
- **Contract extensions**: a built-in one is a folder under `extensions/<id>/` beside the app, with `extension.yaml`,
  `plugin/` and `code/`, found at start by `qorqut.extension_registry`; none of it is named in `config/extensions.json`
  and no wheel is built for its code. treg is the first: `qorqut-code/extensions/treg/` ships in every download, its
  `code/` is loaded from the folder, and its card and key set-up are Qorqbot's. See its
  [README](../extensions/treg/README.md).
- **Native connections**: an extension that provides an MCP connection names the roles it serves (`NativeConnection.roles`); the
  default role packages do not name any extension.

The declaration contract is [extensions.py](../app/qorqut/extensions.py); each package documents its own configuration in its README.
