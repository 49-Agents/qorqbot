# Facts 4: Google Calendar and OpenRouter

Reference tree: `~/qorqbot-public/worktrees/extension-migration-ref` (`dev` `a2da9f62`), paths below relative to it
unless absolute. `J/` = `~/qorqbot-public/worktrees/extensions-joined/`. `LIVE/` =
`~/qorqbot-public/previews/pr11/full-instance`. R = read, I = inferred.

Two corrections to the task's starting points, both R:

- OpenRouter **does** have agent text today, all in core (skill `set-up-voice-input`, instruction `onboarding-openrouter`,
  a step of the `get-set-up` workflow, lines in the `owner-settings` skill and the Qorqbot guide). Contract section 14
  (`qorqut-code/docs/EXTENSION-CONTRACT.md:562`) says it has none. Google Calendar has no text of its own (see G6).
- Google Calendar has **no** Connections card, hand-written or drawn. The three hand-written cards are OpenRouter, treg
  and WhatsApp (`qorqut-code/app/qorqut/connectors.py:19-23`, `qorqut-code/app/qorqut/extension_connections.py:3-4`).
  The joined branch's contract says two (OpenRouter, WhatsApp) (`J/qorqut-code/docs/EXTENSION-CONTRACT.md:570`).

---

# Google Calendar

## G1. Identity

| Item | Value | Evidence |
| --- | --- | --- |
| Extension id | `google_calendar` | R `qorqut-code/extensions/google-calendar/qorqut_google_calendar/extension.py:21` |
| Folder | `qorqut-code/extensions/google-calendar` (hyphen) | R |
| Python package / distribution | `qorqut_google_calendar` / `qorqut-google-calendar` 0.1.0 | R `extensions/google-calendar/pyproject.toml:8-9` |
| Factory | `qorqut_google_calendar.extension:create`, refuses any non-empty config | R `extension.py:31-39` |
| Connection type it supplies | `google` (the `provider` value in `calendar.json`) | R `extension.py:27-28` |
| Id rule | `google_calendar` passes `^[a-z][a-z0-9_]{0,31}$` | R `qorqut-code/app/qorqut/extensions.py:44` |
| Folder rule | Folder must equal id: `google-calendar` fails, must become `google_calendar` | R `qorqut-code/app/qorqut/extension_contract.py:195-196` |
| Package rule | `qorqut_google_calendar` already equals `qorqut_<id>` | R |
| Tool names | Declares no tools. The tools it serves are core's `calendar_*`, which do not start with `google_calendar_` and are shared with Fastmail's `fastmail` provider | R `qorqut-code/app/qorqut/calendar/operations.py:17-18`, `calendar/providers.py:3-5` |
| Tables | None | R `extensions/google-calendar/README.md:21` |
| Name-rule effect | As a shipped id, `google_calendar` makes a future id `google` clash under the id-followed-by-`_` rule | R `qorqut-code/app/tests/test_extension_names.py:95` |

## G2. Code part: what it declares

| Part | Used | Loader on `dev` | Joined branch |
| --- | --- | --- | --- |
| `calendar_providers()` returning `CalendarProvider("google", GoogleCalendar)` | Yes, the only part | **Refused**: not in `CONTRACT_PARTS = {catalog, install, services, setup_handler, tables}` (`qorqut-code/app/qorqut/extension_registry.py:179`), caught by `_unused_parts` (`:268-272`), sentence `NOT_YET` (`:180`) | Same (`J/qorqut-code/app/qorqut/extension_registry.py:179`) |
| `setup_handler` | No | Accepted if added | Same |
| Tools, services, routes, dashboard files, Signoff kinds, sources, notifications, settings | None | n/a | n/a |
| Command-line entry point | `python -m qorqut_google_calendar.connect` (OAuth helper), launched by the native launcher's `calendar-connect` command | Not a declaration part; the contract has no place for it | Same |

How the seam works today (R): the selection collects every extension's `calendar_providers()` into one mapping
(`qorqut-code/app/qorqut/extensions.py:530-546`); `service/runtime.py:677-678` builds `CalendarOperations(runtime,
providers=selection.calendar_providers)`; `calendar/operations.py:134-144` picks the adapter by the connection's
`provider` value, or answers `provider_unavailable`.

## G3. Tools

- Own tools: 0 (R).
- Core tools it serves: 7, `calendar_calendars_list`, `calendar_events_list`, `calendar_event_get`, `calendar_event_create`,
  `calendar_event_update`, `calendar_event_delete`, `calendar_event_respond` (R `calendar/operations.py:17-18`,
  `composition/catalog.py:145-149`).
- Owner approval: none. All four writes have `supports_signoff=False` and act "immediately" (R `calendar/operations.py:92-100`).
- Who gets them: capability `manage_calendar` must be on the profile explicitly (R `agents/resolver.py:53,121-125`); access
  = installation owner, the configured Ordubashy, or an active granted global worker (R `calendar/operations.py:79-90`).
  Ordubashy's role allows all seven (R `qorqut-agentic/.../roles/imported-roles/native/roles/ordubashy/role.yaml:228-234`).
- The tools exist whether or not Google Calendar is selected; without it a `google` connection reports
  `provider_unavailable` (R `extensions/google-calendar/README.md:22-24`).
- Live: `manage_calendar` held by `ordubashy` (active, ordubashy role) and `atlas` (active, global-worker, with
  tool-policy overrides `calendar_calendars_list` and `calendar_event_create` = allow). No other of the 15 profiles (R, script
  over `LIVE/operations/.runtime/operations.sqlite3` table `agent_profiles`, `mode=ro`).

## G4. Set-up today

| Step | Fact | Evidence |
| --- | --- | --- |
| Who supplies the OAuth client | The owner: a Google Cloud project with the Calendar API on, an OAuth consent screen, and a downloaded **Desktop app** client JSON | R `extensions/google-calendar/docs/CALENDAR.md:25-28` |
| How it is started | Terminal only: `qorqbot calendar-connect --name <n> --google-client <file>` runs `python -m qorqut_google_calendar.connect ... --config instance/config/calendar.json`, then adds the factory to `config/extensions.json` | R `qorqut-code/tools/distribution/native_launch.py:1084-1095`; "It cannot be connected from Settings" `app/qorqut/bootstrap/qorqbot_guide.py:160-162` |
| Flow | Installed-app OAuth with PKCE S256, `state` check, `access_type=offline`, `prompt=consent`; scopes `calendar.events` + `calendar.calendars.readonly` | R `connect.py:22,25-50` |
| Redirect | `http://127.0.0.1:<port>/` served by a one-shot HTTP server inside the helper process (default port 8765), 300 s deadline; remote use needs `ssh -L` | R `connect.py:45-56,79`; `docs/CALENDAR.md:39-41` |
| What is stored | One entry under `connections.<name>`: `provider: google`, `email` (primary calendar id), `client_id`, `client_secret`, `refresh_token` | R `connect.py:70-71`; `docs/CALENDAR.md:45-56` |
| Where | `calendar.json`, by core `qorqut.calendar.connect.save_connection` (atomic, via `mkstemp`, so 0600) | R `app/qorqut/calendar/connect.py:12-27` |
| Path | `QORQUT_CALENDAR_CONFIG`, else `<workspace>/config/calendar.json`; native launcher sets it to `instance/config/calendar.json`. Read on every call; refused if group/other bits set | R `calendar/operations.py:118-131`; `native_launch.py:139` |
| Access token | Not stored. Every provider open trades the refresh token for a new access token | R `calendar.py:19-31` |
| Refresh-token renewal | None. A Testing-mode consent screen can expire refresh tokens; the doc only warns | R `docs/CALENDAR.md:42-43` |
| Connections per installation | No limit in code: `connections` is a dict keyed by owner-chosen names, any mix of `google` and `fastmail`; each Google connection is one account's primary calendar only | R `calendar/connect.py:15`; `calendar.py:33-43` |
| Contract kind | `sign-in` (I) | |
| Is `sign-in` built | **No.** `SetupStatus.open_url` and `SetupStart.return_url` exist in the interface (`extensions.py:316-347`) and `accept` is said to take "the returned parameters of a sign-in" (`:354`), but the owner's start passes no `return_url` (`extension_connections.py:184`), no route takes a sign-in's return, and the drawn card shows "not here yet" for `sign-in` (`dashboard/js/extension-cards.js:57`) | R |

What Google Calendar needs from `sign-in`, precisely (R from the code above unless marked):

1. A set-up input **before** the browser step: the OAuth client (`client_id`, `client_secret`, today a JSON file). The
   contract's `setup.fields` exist only with kind `key` (`EXTENSION-CONTRACT.md:198`); one kind per manifest.
2. A redirect target. Today a loopback server in a separate process. Under the contract the return would go to the
   dashboard (`return_url`). I (Google rules, not in this code): a Desktop-app client accepts loopback redirects only, so
   a dashboard reached over a non-loopback address (for example Tailscale https) needs a Web-application client with that
   address registered.
3. Server-held PKCE verifier and `state` between start and return (OpenRouter's code already does this in memory,
   `extensions/openrouter/qorqut_openrouter/extension.py:108-135`).
4. `accept` with `code` and `state`, then the token exchange and a read of `calendars/primary` (`connect.py:59-69`).
5. A **name per connection** and **more than one connection**: the contract has one status per extension
   (`EXTENSION-CONTRACT.md:43`) and `disconnect()` takes no argument (`extensions.py:363`).
6. Storage of the result in the shared `calendar.json` (core reads it there) or a change of core to read Google
   connections from `private/extensions/google_calendar/`.
7. A `needs_attention` path when Google refuses the refresh token (today the error reaches the agent per call:
   `calendar.py:24-29`, `providers.py:76-78`).

## G5. Data and processes

| Item | Fact | Evidence |
| --- | --- | --- |
| Tables | None, in core schema or extension | R README:21; live search below |
| Files it owns | None of its own. Its connections live inside core's provider-neutral `calendar.json`, shared with Fastmail | R |
| Core files keyed by connection id | Personal status labels (`calendar/preferences.py:1-11`, under the runtime's dashboard-preferences folder) and attention-queue discards (`attention_queue.py:26-35`) are keyed by `connection_id` + `calendar_id` + `event_id` | R |
| Background work | None. Reminders use the Routines calendar, not a provider (R `reminders/timing.py:1-3`) | R |
| Outside programs | None; `httpx`, which the app carries (core `calendar/providers.py:12` imports it) | R |

Live (all `ls -la` / key-name scripts, no contents):

| Path | Size, mode | Fact |
| --- | --- | --- |
| `LIVE/config/extensions.json` entry [6] | file 1480 B, 0600 | `qorqut_google_calendar.extension:create`, config `{}`: **selected** |
| `LIVE/config/calendar.json` | 242 B, 0600, 23 Nov | One connection `calendar`, provider `fastmail`. **No Google connection** |
| `LIVE/private/retired-calendar-connections/calendar-before-google-removal-20261023T134313Z.json` | 619 B, 0600 | Old file: connection `personal` provider `google` (keys `email`, `client_id`, `client_secret`, `refresh_token`) and `business` (fastmail) |
| `LIVE/private/google-calendar-desktop-client.json` | 408 B, 0600 | The OAuth client file (name only checked) |
| `LIVE/config/dashboard-1096.env` | 2777 B, 0600 | Holds a `QORQUT_CALENDAR_CONFIG` name |
| Tables in `operations.sqlite3` (923 objects) and `agentic/state.sqlite3` matching google/calendar | none | only `extensions` (0 rows) and `extension_deliveries` (0 rows) match "extension" |
| Package | `qorqut_google_calendar-0.1.0` in `~/qorqbot-releases/dev-555eb46/venv/lib/python3.12/site-packages/` | R |

So on live Google Calendar is selected but serves no connection; the Calendar page shows Fastmail events (I, from the file).

## G6. Agent text

| Text | Where | Tokens | Who | Google-specific? |
| --- | --- | --- | --- | --- |
| Calendar skill | `qorqut-agentic/.../imported-role-skills/native/skills/calendar/SKILL.md` | 733 | Ordubashy role (`ordubashy/role.yaml:33-34`) | No; provider-neutral, says "connecting a provider follows that connector's own instructions" (`:18`) |
| Qorqbot guide, Calendar lines | `app/qorqut/bootstrap/qorqbot_guide.py:90-91, 158-162, 178` | ~40 + 76 | Every prepared agent's skill folders; Ordubashy loads it every session (`:1-6`) | Yes: "shows events only once Google Calendar is connected", `qorqbot calendar-connect` |
| Tool schema text | `google_meet` field `calendar/operations.py:35` (instruction key `operations-create-a-google-meet-link-on-a-google`, text in `tool-instructions/messages.json`); create description "Google Meet on Google events" `:97` | small | Every agent with the calendar tools | Yes, in core |
| Onboarding | `agentic-management/instructions/onboarding-about-you.md:34` "Google Calendar or similar" | n/a | Ordubashy | Mentions only |

No plugin part, no hooks or nudges, no tool-result notes (R; grep found none in the extension).

## G7. Core entanglement (names it by hand)

| path:line | What it does |
| --- | --- |
| `app/qorqut/extensions.py:131-145, 405-407, 530-546` | `CalendarProvider` type and the `calendar_providers` seam (shared with Fastmail) |
| `app/qorqut/service/runtime.py:677-678` | Builds calendar operations with the providers |
| `app/qorqut/calendar/operations.py:35, 97, 118-144` | `google_meet` field and text; reads `calendar.json`; adapter lookup |
| `app/qorqut/calendar/providers.py:3-5` | Docstring names the package; base class `Provider` and helpers the adapter imports |
| `app/qorqut/calendar/connect.py:3` | `save_connection`, which the helper imports |
| `app/qorqut/agentic/upgrade.py:251-253` | `google_calendar` in `SELECTION_IDS` |
| `app/qorqut/agentic/inventory.py:557` | `CalendarProvider` among allowed names |
| `app/qorqut/bootstrap/qorqbot_guide.py:90-91,158-162,178` | Guide text |
| `app/tools/check_installed_host.py:12,49` | Wheel `qorqut-google-calendar` per selection key `google_calendar` |
| `dashboard/js/global-calendar.js:3, 431-432` | Link to `extensions/google-calendar/docs/CALENDAR.md` on GitHub, shown in Testing mode only |
| `dashboard/js/global-calendar.js:158` | Renders "Join Google Meet" for `meet.google.com` links |
| `tools/prepare-local.py:5,10,35-37,98,116,153-156,185,211-212,408,470,486,520` | `--with-google-calendar`, receipt selection key `google_calendar` |
| `tools/distribution/native_launch.py:821-823, 1084-1095` | Factory constant, `BUNDLED_FACTORIES`, `calendar-connect` command |
| `tools/distribution/native_update.py:187-190` | Update refuses selections outside the bundled factories (includes this one) |
| `tools/distribution/runtime_source.py:99` | Source key `google-calendar` |
| `tools/distribution/RUNTIME-CONTENTS.md:28-30` | Text |
| `tools/ci/changes.py:26` | `BUNDLED` path `qorqut-code/extensions/google-calendar/` |
| `.github/workflows/release-checks.yml:74`, `macos-checks.yml:128` | `--with-google-calendar` |
| Docs | `docs/EXTENSIONS.md:6,42-45`, `docs/CALENDAR.md` (6 hits), `docs/INSTALLATION.md` (8 hits shared with OpenRouter), `docs/REPOSITORIES.md`, `docs/EMAIL-OWNERSHIP.md`, `docs/INSTALLED-TOOLING.md`, `docs/distribution/*` |

Tests: no adapter tests anywhere. The README's `python -m pytest tests` (`README.md:26-33`) points at a folder that does not
exist (R `ls -a`); `app/tests` has no `googleapis` or `"google"` provider test (R grep). Mentions only in
`tools/distribution/tests/test_native_launch_treg.py:14,32,45`, `test_native_launch_openrouter.py:14,34,49`,
`app/tests/test_extension_names.py:95`, `tools/ci/tests/test_changes.py:23`.

## G8. Packaging and delivery

- Wheel built by `prepare-local.py --with-google-calendar`; CI release builds pass it for Linux and Mac
  (R workflows above). Shipped in the runtime; **not selected** at launch (unlike treg/OpenRouter/WhatsApp), only by
  `calendar-connect` (R `native_launch.py:1073-1095`).
- Windows: runs inside WSL (I, contract line 193); the loopback flow there not checked.
- Third-party: `httpx>=0.27,<1`, carried by the app (R `pyproject.toml:15`). Pins `qorqut-core==1.3.0.dev0` (R).
- Licence files: `LICENSE`, `LICENSES/Apache-2.0.txt`, `RELEASE-LICENSES.json`; expression at `pyproject.toml:6` (R).

## G9. What does not fit

| Need | Contract / code | Kind |
| --- | --- | --- |
| Supply an adapter to core's `calendar_*` tools | `calendar_providers` refused (`extension_registry.py:179`); contract has no "provider for a core tool" part | Allowed in principle ("other parts refused for now", `:176-178`), not built |
| Tools named `<id>_...` | Its tools are core `calendar_*`, shared with Fastmail | Forbidden if the tools move into the extension under those names |
| Owner-supplied OAuth client, then browser sign-in | One `setup.kind`; fields only with `key` | Not built (`sign-in`), and the combination is not in the contract |
| Several accounts, each named | One status per extension, `disconnect()` without argument | Not in the contract |
| Credentials in `config/calendar.json`, shared with Fastmail | Rule 10: keys under `private/extensions/<id>/` | Forbidden as is |
| Terminal helper `calendar-connect` | Contract: set-up on the card; no command-line entry | Not in the contract |
| Folder `google-calendar`, package directly in it | Folder = id; package under `code/` | Forbidden as is |
| Selected in `config/extensions.json` | A found folder whose id is also selected is refused (`extension_registry.py:150-151`) | Forbidden; entry must be removed at carry-over |
| `agents.allowed`: who gets calendar tools today is decided by `manage_calendar` | Contract switches per role/agent | Two mechanisms would overlap (I) |
| Adapter imports core helpers `qorqut.calendar.providers`, `qorqut.calendar.connect` | "Which helpers an extension may import" not decided (`EXTENSION-CONTRACT.md:648`) | Open |
| No dormancy test | Rule 9 | Not checked by the checker (`:478`) |

## G10. What an existing installation must carry over

| What | From | To (contract) | If not carried |
| --- | --- | --- | --- |
| Selection entry | `config/extensions.json` factory `qorqut_google_calendar.extension:create` | removed; folder found at start | Folder refused as "also selected" |
| Google connections (client id/secret, refresh token, email, name) | `config/calendar.json` `connections.<name>` with `provider: google` | `private/extensions/google_calendar/` or left in `calendar.json` (owner/design choice) | Calendar events of that account stop |
| Connection names | `calendar.json` keys | must stay the same strings | Personal status labels and queue discards keyed by `connection_id` orphan (`calendar/preferences.py`, `attention_queue.py:26-35`) |
| Fastmail connections in the same file | `calendar.json` | stay where core reads them | Fastmail calendar breaks |
| `QORQUT_CALENDAR_CONFIG` | launcher env / `dashboard-1096.env` | unchanged unless the path moves | Core reads the wrong file |
| `manage_calendar` grants | `agent_profiles` | unchanged, or mapped to switches | Agents lose or gain calendar tools |
| Live leftovers | `LIVE/private/google-calendar-desktop-client.json`, `LIVE/private/retired-calendar-connections/*.json` | owner's choice | Nothing breaks (no live Google connection) |
| Update gate | `native_update.py:187-190` accepts the old factory | must keep accepting it, as joined does for treg (`J/qorqut-code/tools/distribution/native_launch.py:768-772`) | App update refused |

---

# OpenRouter

## O1. Identity

| Item | Value | Evidence |
| --- | --- | --- |
| Id | `openrouter` (passes the id rule) | R `extensions/openrouter/qorqut_openrouter/extension.py:36`; `extensions.py:44` |
| Folder | `qorqut-code/extensions/openrouter` (equals id) | R |
| Package / distribution | `qorqut_openrouter` / `qorqut-openrouter` 0.1.0 | R `pyproject.toml:8-9` |
| Tools | `openrouter_status` (fits `<id>_`) | R `operations.py:18` |
| Tables | None | R `README.md:62` |
| Routes | `/api/root/extensions/openrouter/{key,connect,transcribe}` | R `extension.py:75-79` |
| Config keys | `transcription_model` (default `openai/whisper-large-v3-turbo`), `transcription_provider` (default `groq`) | R `config.py:28-30` |

## O2. Code part: what it declares

| Part | Loader on `dev` | Joined |
| --- | --- | --- |
| `catalog()` (1 entry) | Accepted (`extension_registry.py:179`) | Same |
| `install(runtime)`: records `instance_root`, registers the operation into `runtime.registry` | Accepted | Same |
| `policy_rules()` (Ordubashy-only deny rule, `operations.py:79-86`) | **Refused** (`extension_registry.py:179, 268-272`) | Same |
| `owner_routes()` (3 routes) | **Refused** | Same |
| `error_statuses()` (`openrouter_key_refused` → 422) | **Refused** | Same |
| `status()` and `change_key()` methods, duck-typed, called by core `connectors.py:50-54` and `domains/settings_tools.py:280-291` | Not declaration parts; `_unused_parts` checks only `Extension` members, so passes (I from `:268-272`) | Same |
| `setup_handler` | Not used | `KeySetup` available (`J/.../extension_setup.py`) |
| Services, background loops, tables, Signoff kinds, sources, notifications | None | |
| Launcher step | `select_openrouter` on every launch (`native_launch.py:847-851, 1075`) | still there (I, not re-read) |

Imports of core internals (R): `qorqut.private_files` (`config.py:26`), `qorqut.transport.http.response/read_json/check_body_length`
(`extension.py:174,184,209`), `qorqut.management.ManagementService._coordinator` (private, `operations.py:47-50`),
`qorqut.extensions.OwnerRoute`.

## O3. Tools

- 1 tool, `openrouter_status`, read, `supports_signoff=False`, Global scope, MCP only (R `operations.py:53-57`). Never
  returns the key; with a key it calls OpenRouter `/api/v1/key` for limit and use (R `:64-76`).
- Who: the configured Ordubashy only, by its own `access` check (R `:41-51`) and the policy rule (R `:79-86`). No role
  file names it (R grep of `roles/`).
- Live: Ordubashy is the only active `ordubashy`-role profile with that name (R `agent_profiles`); the policy gives the
  tool to no other role (R). Live profile `tool_policy` has no `openrouter` key for any agent (R script).

## O4. Set-up today

| Path | Fact | Evidence |
| --- | --- | --- |
| Owner sign-in | Card **Connect** → `POST connect {action: start}` → PKCE verifier kept in process memory, browser sent to `https://openrouter.ai/auth?callback_url=<dashboard origin>/...`; return `?code=` read by `voice-input.js`, `POST connect {action: finish, code}`; 15-minute window; refused unless origin is localhost or https | R `extension.py:108-142`; `dashboard/js/voice-input.js:69-96`; `README.md:21-31` |
| Owner paste | **Paste a key** → `POST key {key}`; checked with OpenRouter before save; `{key: null}` removes | R `extension.py:94-105`; `connectors.js:431-445` |
| Ordubashy | `settings_set` setting `extension_key` value `{extension: openrouter, environment_key: <Global Settings variable>}`; core reads that variable from Global Settings and calls `change_key` | R `domains/settings_tools.py:45, 71-72, 243-247, 269-291` |
| Agent text telling him to | `set-up-voice-input` SKILL.md:30-33; `owner-settings` SKILL.md:25,46; the tool's own result text `HOW_TO_CONNECT` (`operations.py:24-28`: "When Global Settings already holds a key, connect it yourself with settings_set") | R |
| Where stored | `<instance>/config/openrouter-key`, 0600, by its own `save_key`/`remove_key` (temp file + `os.replace` + `fsync_directory`) | R `config.py:35, 62-104` |
| Environment / settings | None carry the key for the extension; Global Settings variable is only a source for Ordubashy's path | R |
| Contract kind | Both `sign-in` and `key` today. Manifest takes one kind | R `EXTENSION-CONTRACT.md:179,197-198` |
| Built | `key`: yes (card + `KeySetup`). `sign-in`: no (see G4) | R |

Compared with treg on the joined branch (treg had the same arrangement on `dev`):

| | OpenRouter on `dev` | treg on joined branch |
| --- | --- | --- |
| Key file | `config/openrouter-key` | `setup.json` in treg's private folder through `KeySetup` (R `J/qorqut-code/extensions/treg/code/qorqut_treg/extension.py:10,26,59-63`) |
| Key-saving code | Its own (`config.py:90-104`) | Qorqbot's `KeySetup` |
| Ordubashy's path | Global Settings variable name through `settings_set extension_key` | `extensions_setup` action `give` with the value; held in process memory under a reference, never in plan, receipt, log or Global Settings (R `J/.../extension_operations.py:9-16, 158-212`) |
| `KEYED` | `{openrouter, treg}` (`connectors.py:47`) | `{openrouter}` (`J/.../connectors.py:48`) |
| `settings_set` text | "openrouter or treg" (`settings_tools.py:45`) | "openrouter" (`J/.../settings_tools.py:45`) |
| Card | hand-written | drawn (`J/.../EXTENSION-CONTRACT.md:570`) |
| Carry-over | n/a | `migrate_treg` moves `config/treg-key` and ceiling into the private folder, removes the `extensions.json` entry; update accepts the old factory (R `J/qorqut-code/tools/distribution/native_launch.py:735-737, 768-772, 860-880`) |
| Contract text | `J/.../EXTENSION-CONTRACT.md:110,124-125` | Ordubashy may give a key with `extensions_setup`; never to Global Settings |

## O5. Data and processes

| Item | Fact |
| --- | --- |
| Tables | None (R README:62; live search: none) |
| Recordings | Not kept; streamed to OpenRouter, up to 20 MB (R `extension.py:41, 204-221`) |
| Background work | None (R) |
| Outside requests | `openrouter.ai` only, no redirects: `/api/v1/auth/keys`, `/api/v1/key`, `/api/v1/audio/transcriptions` (R `client.py:18, 31-36, 112-154`) |
| In-memory state | Pending sign-in verifier; lost on restart (R `extension.py:66, 117-118`) |

Live:

| Path | Size, mode | Fact |
| --- | --- | --- |
| `LIVE/config/extensions.json` entry [7] | 0600 | `qorqut_openrouter.extension:create`, config `{}`: **selected** |
| `LIVE/config/openrouter-key` | 74 B, 0600, 22 Nov | Key saved (status `connected`, I) |
| `LIVE/config/extensions.json.before-openrouter-20261119` | 30128 B, 0600 | Backup from the selection change |
| `LIVE/operations/.env` (Global Settings) | 1877 B, 0600 | Holds a variable named `OPENROUTER_API_KEY` (name only) |
| `LIVE/config/agentic-layer.json` | 2.4 MB | Contains `set-up-voice-input` and `onboarding-openrouter` (1 mention each) |
| Package | `qorqut_openrouter-0.1.0` in `dev-555eb46/venv/.../site-packages/` |

## O6. Agent text

| Text | Path | Tokens | Who, how |
| --- | --- | --- | --- |
| Skill `set-up-voice-input` | `qorqut-agentic/.../operations/agentic-management/skills/set-up-voice-input/SKILL.md` | 638 | `agentic-management` package, `when_to_use` "Ordubashy only" (`agentic-management/agentic.yaml:31-35`) |
| Instruction `onboarding-openrouter` | `.../agentic-management/instructions/onboarding-openrouter.md` | 425 | Step `voice-input` of workflow `get-set-up` (`workflows/get-set-up.yaml:11-13`) |
| `get-set-up` workflow wrap-up line "whether voice input is on" | `get-set-up.yaml:15-21` | small | Ordubashy |
| `owner-settings` skill lines | `.../imported-role-skills/native/skills/owner-settings/SKILL.md:25,46,54`; description `imported-role-skills/agentic.yaml:159,165` | part of 723 | Ordubashy role (`ordubashy/role.yaml:37-38`) |
| `onboarding-connect-tools.md:48` | "OpenRouter has its own step after this one" | small | Ordubashy |
| Qorqbot guide paragraph | `app/qorqut/bootstrap/qorqbot_guide.py:126-133` | ~197 | Every prepared agent; Ordubashy every session |
| Tool description and result text | `operations.py:23-30` (`USES`, `HOW_TO_CONNECT`, `DESCRIPTION`) | ~110 | Ordubashy, in the tool list and results; the only text written in the extension |

No hooks, nudges or tool-result notes of the contract kind (R).

## O7. Core entanglement

What it is used for (R): voice input only, in Chat and in Focus notes. Not background work, not an agent's model, not
context processing (R `README.md:62-64`; grep for `openrouter` across `qorqut-code/app/qorqut` finds no other caller).
Core Python imports nothing from `qorqut_openrouter` (R grep: only docstring `connectors.py:6`). Core **dashboard** code
depends on its routes, so voice input is a core screen feature whose back end is the extension:

| path:line | What it does |
| --- | --- |
| `dashboard/js/voice-input.js:1-311` | Microphone, recording, `POST /root/extensions/openrouter/transcribe` (`:198`), sign-in finish from `?code=` (`:69-96, 311`), status from `/root/connectors` entry `openrouter` (`:107-113`) |
| `dashboard/index.html:166` | Loads `voice-input.js` |
| `dashboard/js/chat-view.js:661-663` | Attaches the microphone to the Chat composer |
| `dashboard/js/focus-text.js:171-175` | Attaches it to Focus notes |
| `dashboard/js/display-sync.js:65` | Refreshes it |
| `dashboard/css/chat-view.css:146` | Microphone styles |
| `dashboard/js/connectors.js:9, 18-23, 52-55, 69-70, 425-429, 431-445` | Hand-written card (below) |
| `dashboard/js/settings.js:49` | Search words |
| `app/qorqut/connectors.py:3,6,20,47,50-54` | Catalog entry, `KEYED`, status via `extension.status()` |
| `app/qorqut/domains/settings_tools.py:45,243-247,280-291` | `extension_key` setting |
| `app/qorqut/extension_connections.py:4` | Names the hand-written cards |
| `app/qorqut/agentic/upgrade.py:252-253` | `SELECTION_IDS` |
| `app/qorqut/bootstrap/qorqbot_guide.py:126-133` | Guide |
| `app/tools/check_installed_host.py:50` | Wheel per selection key |
| `tools/prepare-local.py:5,11,44-47,100,118,154-156,186,215-216,409,471,490-491,521` | `--with-openrouter` |
| `tools/distribution/native_launch.py:819, 823, 847-851, 1075` | Factory, bundled set, selected on every launch |
| `tools/distribution/native_update.py:187-190` | Bundled set |
| `tools/distribution/runtime_source.py:101`, `RUNTIME-CONTENTS.md:33-36` | Source key, text |
| `tools/distribution/check_optional_extensions_probe.py:35-37` | Expects it selected |
| `tools/ci/changes.py:26` | `BUNDLED` path |
| `.github/workflows/*.yml` (above) | `--with-openrouter` |
| Agent text files (O6) | core agentic resources |
| Docs | `docs/EXTENSIONS.md:46-50`, `docs/OWNER-SETTINGS-TOOLS.md`, `docs/INSTALLATION.md`, `dashboard/docs/SHARED-CHAT-VIEW-CONTRACT.md`, release notes 1.6.0/1.6.1 |

Hand-written card vs the contract's drawn card (R `connectors.js` vs `extension-cards.js`): the OpenRouter card has an
OAuth round trip that leaves the page and finishes from the returned address; two buttons on one card (Connect and
Paste a key); Change key / Remove key; copy blocks `does`, `why`, `privacy`, `needs`, `steps`; its own icon; its own
status words (`connected`, `not_set_up`, `not_installed`); and it drives the Chat/Focus microphone through
`voiceInput.refresh()`. The drawn card has fields for `key`, Disconnect, Cancel, per-agent switches, install/update/remove,
and for `sign-in` only the "not here yet" note (`extension-cards.js:48-57`). The OpenRouter card has no per-agent switch.

Tests: `app/tests/test_openrouter_extension.py`, `test_connectors.py`, `test_settings_tools.py`, `test_extension_setup.py`,
`test_extension_setups.py`, `test_native_update_check.py:352`; `dashboard/tests/voice-input.test.js`,
`chat-voice-send.test.js`, `focus-notes-voice.test.js`, `connectors-model.test.js`, `extension-cards.test.js`;
`tools/distribution/tests/test_native_launch_openrouter.py`, `test_native_launch_whatsapp.py`; `tools/ci/tests/test_changes.py`.

## O8. Packaging and delivery

- Wheel by `prepare-local.py --with-openrouter`; CI builds pass it for Linux and Mac; launcher selects it on every
  installation that carries the wheel (R).
- No platform-specific pieces; the microphone and sign-in need localhost or https (R `README.md:30-31, 50-51`).
- Third-party: none (standard library), pins `qorqut-core==1.3.0.dev0` (R `pyproject.toml:15`).
- Licence files as for Google Calendar (R).

## O9. What does not fit

| Need | Contract / code | Kind |
| --- | --- | --- |
| Owner routes `key`, `connect`, `transcribe` | `owner_routes` refused (`extension_registry.py:179`); contract routes are Qorqbot's for set-up only | Not built for extensions; `transcribe` is a feature route, not set-up |
| `policy_rules`, `error_statuses` | Refused | Not built |
| Two set-up ways (sign-in + paste) | One `setup.kind` | Not in the contract |
| Sign-in via dashboard return | `sign-in` | Not built |
| Key in `config/openrouter-key`, own save code | Rule 10: `private/extensions/openrouter/` via Qorqbot's helpers | Forbidden as is |
| Ordubashy sets key from Global Settings | `J` contract: never through Global Settings (`J/.../EXTENSION-CONTRACT.md:124-125`); `dev` contract: Ordubashy never gives a key (`EXTENSION-CONTRACT.md:108`) | Forbidden |
| Core dashboard microphone calling extension routes | Rule 13: extension ships dashboard files only for what the card cannot show | Allowed in principle, not built (no extension dashboard files loaded for contract extensions; `assets`/`web` parts refused) (I from `:179`) |
| Tool for Ordubashy that reports set-up state and tells how to connect | Rule 5 (section 10): no tool for setting itself up; `extensions_setup` covers status | Overlaps; `openrouter_status` also reports spend, which `extensions_setup` does not |
| `ManagementService._coordinator` import | Helpers question open (`EXTENSION-CONTRACT.md:648`) | Open |
| Selected in `extensions.json` and by launcher | Same id found and selected is refused (`extension_registry.py:150-151`) | Must be dropped from launcher and file |
| Agent text in core agentic resources | Contract: text only in the plugin part | Forbidden as is |

## O10. What an existing installation must carry over

| What | From | To | If not carried |
| --- | --- | --- | --- |
| Key | `config/openrouter-key` (0600) | `private/extensions/openrouter/` (e.g. `KeySetup`'s `setup.json`) | Voice input stops; owner must connect again |
| Selection entry and `transcription_*` config | `config/extensions.json` | removed; config to the private folder or manifest default (as treg's ceiling) | Folder refused; an owner's own model choice lost |
| Launcher selection | `select_openrouter` | removed | Entry comes back each launch, folder refused |
| Update gate | `native_update.py:187-190` | keep accepting the old factory | App update refused |
| Global Settings `OPENROUTER_API_KEY` | `operations/.env` | owner's choice (stays, or deleted) | Nothing breaks; an agent-readable copy remains |
| Agent text | core `agentic-management` and `owner-settings` | `plugins/openrouter/` | Ordubashy keeps telling the old path |
| Voice-input dashboard code | core dashboard | stays core or becomes extension files | Microphone gone or pointing at a missing route |

---

# Questions for the owner

1. Is Google Calendar built in or downloadable (contract options: `built-in`, `downloadable`)?
2. Is OpenRouter built in or downloadable?
3. Does the owner still supply their own Google OAuth client, as today, or is another source wanted (the code holds only the owner-supplied way)?
4. How many Google accounts may one installation connect: many named connections as today, or one?
5. Do the `calendar_*` tools stay core with Google Calendar only supplying the `google` connection type, or move into the extension (which the tool-name rule would make `google_calendar_*`, separate from Fastmail's)?
6. Which roles may have Google Calendar (`agents.allowed`, `on_after_setup`): today the `manage_calendar` grant decides, held on live by Ordubashy and atlas?
7. Which single set-up kind does OpenRouter's manifest name, `sign-in` or `key`, or should the contract allow both on one card as today?
8. May Ordubashy still set the OpenRouter key from a Global Settings variable, or only by the `give` hand-in as treg on the joined branch?
9. Does the live `OPENROUTER_API_KEY` in Global Settings stay or get deleted after carry-over?
10. Does voice input stay core dashboard code that works only when OpenRouter is ready, or become dashboard files of the extension?
11. Does `openrouter_status` stay (it reports spend, which `extensions_setup` does not), or go in favour of `extensions_setup` status?
12. What happens to the live leftovers `private/google-calendar-desktop-client.json` and `private/retired-calendar-connections/`: carried into the extension's private folder, left, or deleted?

# Not checked

- Windows (WSL) and Mac behaviour of `calendar-connect`'s loopback flow and of OpenRouter's return; not run.
- How the live service is started and whether `native_launch.py` runs on live (so whether a launcher carry-over would run there); live uses `deployment/` scripts of the release (seen by `ls` only).
- Whether live Ordubashy's tool list at runtime holds `openrouter_status`; read from policy code and profiles only.
- Whether agents can read Global Settings values (taken from the contract text, tool not traced).
- How the `agentic-management` package reaches Ordubashy (only its `when_to_use` text read).
- Joined branch beyond treg, `extension_operations.py`, `connectors.py`, `settings_tools.py`, `extension_registry.py:179` and its contract lines quoted.
- Fastmail's calendar provider (another agent's area), though it shares the `calendar_providers` seam and `calendar.json`.
- Google OAuth redirect rules for Desktop vs Web clients: outside knowledge, not in the code.
- No tests run.
