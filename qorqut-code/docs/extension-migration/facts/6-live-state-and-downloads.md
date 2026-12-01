# 6. Live state and downloads

Inventory agent 6, 2026-11-28. Read only. Code: reference tree `a2da9f62` (here "ref"), live release
`~/qorqbot-releases/dev-555eb46` ("live", commit `555eb462`, 43 commits behind ref), joined branch
`~/qorqbot-public/worktrees/extensions-joined` ("joined"). `<inst>` = `~/qorqbot-public/previews/pr11/full-instance`,
which the service sees as `~/qorqut-v1.2` (unit `BindPaths=`, read in `systemctl cat qorqbot-pr11-full`).
No secret values were printed: config files were read as key names, value types and lengths only.

## Part A. The owner's live installation

### A1. Selected, installed, set up, switched off

Selection file the service reads: `--extensions-config ~/qorqut-v1.2/config/extensions.json` (unit ExecStart, read).
It holds 8 entries (read, factory names only). The agentic layer records `selected_extensions = [content, fastmail, paper,
telegram, whatsapp]` (`<inst>/config/agentic-layer.json`, read; same in `live/deployment/instruction-plan.json`).

| Extension | Package in live venv (version) | In `config/extensions.json` (config key names) | Extension id (class `id`) | Set up? (state file: path, mode) | Switched off? |
| --- | --- | --- | --- | --- | --- |
| WhatsApp | `qorqut_whatsapp` 0.1.0, platform wheel with helper, "release-job-wheel-of-committed-source" (`live/manifest.json`) | yes, `{}` | `whatsapp` | yes: `config/whatsapp-personal.json` (600, binding v2: agent_id, binary, socket, sha256, managed_send); `private/whatsapp/session.sqlite3` holds 1 `whatsmeow_device` row (count read); receiver running (pid under `qorqbot-pr11-full.service` cgroup) | no switch exists |
| Telegram | `qorqut_telegram` 0.1.0 | yes, `{}` | `telegram` | yes: `config/telegram.json` (600, `enabled: true`, 11 keys incl. `bot_token_file`, `chats`, `program_gateway`) | `enabled: true` |
| Fastmail | `qorqut_fastmail` 0.2.1 | yes, `admin_token_file`, `engine_url` | `fastmail` | yes: `private/fastmail-admin-token` (600, 65 B); email engine unit active | no |
| Email engine | not in venv; separate system service `/opt/qorqut-email/runtime/project-dbf217d` | n/a | n/a | unit `bazarlyk-email-engine.service` active, user `qorqut-mail` | n/a |
| treg | **absent** (no `qorqut_treg` in venv; source folder is in `live/src/qorqut-code/extensions/treg`) | **no** | n/a | **no**: no `config/treg-key` (ls of `<inst>/config`, read); treg key path is `config/treg-key` (`qorqut_treg/config.py:50-51`, ref) | n/a |
| OpenRouter | `qorqut_openrouter` 0.1.0 | yes, `{}` | `openrouter` | key file present: `config/openrouter-key` (600, 74 B); status is "key file exists" (`qorqut_openrouter/config.py:62-67`) — set up (inferred from those two) | no |
| Google Calendar | `qorqut_google_calendar` 0.1.0 | yes, `{}` | `google_calendar` | **not connected to Google**: `config/calendar.json` has one connection whose `provider` is `fastmail` (value checked against an enum only); `private/google-calendar-desktop-client.json` (600, 408 B) present; `private/retired-calendar-connections/calendar-before-google-removal-20261023T134313Z.json` (600) | no |
| Paper | `qorqut_paper` 0.1.0 | yes, `command`, `host{audience,base_url,dashboard_origin,private_key_file,subject}`, `token_root` | `paper` | yes: paper service units running (A6); 33 agent token files under `~/.config/bazarlyk/email-outreach/agents` (600) | no |
| Content (+ content-library) | `qorqut_content` 0.1.0, `qorqut_content_library` 0.7.0 | yes, `schema_version`, `enabled` | `content` | n/a | **`enabled: false`** (read). Tools still offered: Ordubashy `content_get`, `content_list`; atlas 8 `content_*` tools (A4) |
| Cloudflare helper | `qorqut_cloudflare_compat` 0.1.0 (wheel carried from earlier release) | yes, `{}` | `cloudflare_compat` | yes: `.secrets/cloudflare-token-provisioner.json` (600, 219 B) and `config/private-files/files/qorqut/.secrets/cloudflare-token-provisioner.json` (600, 219 B, named by env `QORQUT_CLOUDFLARE_ZONE_READER`) | no |

Ids vs contract naming (inferred from ids above and tools in A4): `cloudflare_compat` tools are `cloudflare_*`, not
`cloudflare_compat_*`; `google_calendar` tools are `calendar_*`; Paper's tables are `outreach_*` and `integration_*`, not
`paper_*`.

### A2. Where keys, sign-in state and data sit (no contents)

| Extension | Path (relative to `<inst>` unless `~`/absolute) | Kind | Mode | Size |
| --- | --- | --- | --- | --- |
| WhatsApp | `config/whatsapp-personal.json` | key (binding, send-secret path) | 600 | 586 B |
| WhatsApp | `private/whatsapp-personal-send.key` | key | 600 | 64 B |
| WhatsApp | `private/whatsapp/session.sqlite3` (+wal, shm) | sign-in state | 600 | 8.2 MB + 4.1 MB |
| WhatsApp | `private/whatsapp/messages.sqlite3` (+wal, shm) | data | 600 | 8.4 MB + 4.1 MB |
| WhatsApp | `private/whatsapp/pair.log`, `reader.lock`, `tmp/` | log / lock | 600 | 516 B |
| WhatsApp | `private/whatsapp-personal/` (old link: session, messages, 2 `revoked-session-*` folders, 3 `pair-*.png` code images from 2026-10-18) | old sign-in state + data | 600 | 24 MB |
| WhatsApp | `runtime/connectors/whatsapp-personal/97a05c28…/whatsapp-personal` | helper binary (named in binding) | dir 700 | — |
| WhatsApp | `run/wa/read.sock`, `run/wa/send.sock` | sockets | 600 | — |
| WhatsApp | `logs/whatsapp/receiver.log` | log | 600 | 13 KB |
| Telegram | `config/telegram.json` | key refs + chat ids + gateway producers (`secret_sha256`) | 600 | 1.4 KB |
| Telegram | `~/.config/qorqut/telegram/bot-token-20260930-r2` (named by `bot_token_file`), also `bot-token-20260930`, `local-programs.secret`, `config.json` | key | 600 | 47/47/44/1856 B |
| Telegram | `config/private-files/files/.config/qorqut/telegram/config.json` (env `QORQUT_TELEGRAM_CONFIG_FILE`) | config | 600 | 1.2 KB |
| Telegram | `extensions/telegram/` (`outbound-media/` mtime 2026-11-27, `spool/`, `poller-*.lock`); state dir set at `qorqut_telegram/extension.py:56` (live) | data / lock | dir 700 | 12 KB |
| Telegram | `~/.local/state/qorqut/telegram/` (`notify.sock` named by `program_gateway.socket_path`; also `outbound-media/`, `spool/`, `poller-*.lock`, older mtimes) | socket / old data | 700 | — |
| Fastmail | `private/fastmail-admin-token` (named by `admin_token_file`) | key | 600 | 65 B |
| Fastmail / calendar | `config/calendar.json` (env `QORQUT_CALENDAR_CONFIG`): Fastmail CalDAV connection with `username`, **`app_password` inline**, `identities` | key | 600 | 242 B |
| Email engine | `config/dashboard-1096.env` holds `EMAIL_READ_TOKEN`, `EMAIL_ADMIN_TOKEN` inline and `EMAIL_SEND_TOKEN_FILE` → `config/private-files/files/qorqut/private/email-send-token` | key | 600 | 2.8 KB / 65 B |
| Email engine | `/var/lib/qorqut-email` (owner `qorqut-mail`, 700, not readable), `/var/lib/qorqut-email-recovery` (root 700), `/etc/qorqut-email` | data | 700/750 | not readable |
| treg | `config/treg-key` | key | — | absent |
| OpenRouter | `config/openrouter-key` | key | 600 | 74 B |
| OpenRouter | `config/extensions.json.before-openrouter-20261119` (old selection, 30 KB) | backup | 600 | 30 KB |
| Google Calendar | `private/google-calendar-desktop-client.json` | key (OAuth client) | 600 | 408 B |
| Google Calendar | `private/retired-calendar-connections/…20261023T134313Z.json` | old sign-in state | 600 | 619 B |
| Paper | `config/private-files/files/.config/bazarlyk/qorqut/outreach-assertions.key` (named by `host.private_key_file` and env `QORQUT_OUTREACH_PRIVATE_KEY_FILE`) | key | 600 | 119 B |
| Paper | `~/.config/bazarlyk/email-outreach/agents/` (named by `token_root`; 33 files) | key (per agent) | 600 | — |
| Paper | `~/.config/bazarlyk/email-outreach/` (`config.toml`, `email-outreach.env`, `engine-email.token`, `owner-password.txt`, `qorqut.token`, `qorqut-assertions.pub`) | key / config | 600 | — |
| Paper | `extensions/paper/agents/` (code default when `token_root` unset, `qorqut_paper/native.py:37-38`) | key folder | 700 | empty |
| Paper | `~/.local/share/bazarlyk/email-outreach/outreach.sqlite3` (+wal, shm) | data | **644** | 603 MB |
| Paper | `~/.local/share/paper/releases/7752a7e…/` (service code), `operator-repairs/` | program | 755/700 | — |
| Paper | `operations/agents/<agent>/.qorqut/integrations/outreach-paper/mcp` (11 agents) | tool-server launcher | 600 | 650 B (Ordubashy's) |
| Cloudflare | `.secrets/cloudflare-token-provisioner.json`; default path `<workspace>/.secrets/…` with `QORQUT_TERMINAL_WORKSPACE=~/qorqut-v1.2` (`qorqut_cloudflare_compat/operations.py:86-89`) | key | 600 | 219 B |
| Other (core env) | `config/dashboard-1096.env` also holds `DEEPSEEK_API_KEY` inline | key | 600 | — |

### A3. Database tables

Live operations database `operations/.runtime/operations.sqlite3` (opened `mode=ro`): 185 tables. Extension-owned ones:

| Table | Rows | Declared by | Name starts `<id>_`? |
| --- | --- | --- | --- |
| `telegram_messages` | 2441 | `qorqut_telegram/schema.py` via `storage()` (`extension.py:23`) | yes |
| `telegram_outbox` | 2209 | same | yes |
| `telegram_cleanup_jobs` | 1445 | same | yes |
| `telegram_signoff_posts` | 1433 | same | yes |
| `telegram_updates` | 309 | same | yes |
| `telegram_owner_inputs` | 279 | same | yes |
| `telegram_events` | 2 | same | yes |
| `telegram_state` | 1 | same | yes |
| `telegram_file_payloads` | 23 | `qorqut_telegram/media_schema.py:26` | yes |
| `overseer_telegram_associations` | 0 | **core** `qorqut/overseer/schema.py` | no (core table naming telegram) |
| `outreach_assertions` | 50330 | `qorqut_paper/schema.py` via `storage()` (`extension.py:61`) | no (`paper_` expected) |
| `outreach_sends` | 1775 | same | no |
| `outreach_handoffs` | 318 | same | no |
| `outreach_events` | 54 | same | no |
| `outreach_project_registrations` | 17 | same | no |
| `outreach_project_routes` | 17 | same | no |
| `outreach_agent_credentials` | 11 | same | no |
| `outreach_route_settings` | 1 | same | no |
| `integration_principals` | 1 | same (`qorqut_paper/schema.py:13`) | no |
| `integration_projects` | 18 | same | no |
| `content_session_invocations` | 39 | `qorqut_content/schema.py` via `storage()` (`extension.py:62`) | yes |
| `extensions` | 0 | core `composition/installed_extensions.py:21` (contract registry) | — |
| `extension_deliveries` | 0 | core `composition/extension_deliveries.py:16` | — |
| `extensiontables` (contract record of extension tables) | absent | core `composition/extension_tables.py:39` | — |

`credentials` (37 rows) is core (`composition/schema_ddl.py`, principal tokens). Fastmail, WhatsApp, OpenRouter,
Google Calendar, Cloudflare and treg have no table in the operations database. `qorqut_fastmail/legacy.py` holds
`email_*` CREATE statements; none of those tables exists on live (read).

Other SQLite files an extension owns:

| File | Tables (rows) |
| --- | --- |
| `private/whatsapp/messages.sqlite3` | changes 22412, chats 420, messages 21998, metadata 2, send_requests 9 |
| `private/whatsapp/session.sqlite3` | 17 `whatsmeow_*` tables (device 1, contacts 3056, message_secrets 21456, sessions 331, …) |
| `private/whatsapp-personal/messages.sqlite3` (old) | changes 23733, chats 970, messages 22153, metadata 2, send_requests 27 |
| `private/whatsapp-personal/session.sqlite3` (old) | 17 `whatsmeow_*` tables (device 1, …) |
| `~/.local/share/bazarlyk/email-outreach/outreach.sqlite3` (Paper service) | 99 tables, e.g. jobs 696530, events 65224, contacts 2086, campaigns 88, `saas_*` 0 rows |
| `/var/lib/qorqut-email/…` (email engine) | not readable |

### A4. Which of the 11 active agents have which extension's tools

Sources: tool names in `--allowedTools` of each running agent process (`/proc/<pid>/cmdline`, names only; no tool
arguments read) for 7 running agents; `read_operations` in `operations/agents/<id>/.qorqut/registration.json` (read tools
only) for the 4 not running; `profile_json` in `agent_profiles` (plugins, capabilities, `tool_policy.overrides` keys).

| Agent (role) | Running | Extension tools on the Qorqut tool server | Attached tool servers | Mechanism seen |
| --- | --- | --- | --- | --- |
| ordubashy (ordubashy) | yes | calendar 7, cloudflare 3, content 2, fastmail 20, openrouter 1 (`openrouter_status`), paper 3, telegram 4, whatsapp 2 (`whatsapp_send`, `whatsapp_setup`) | Paper `email-outreach serve-mcp`; WhatsApp helper `whatsapp-personal mcp` (`whatsapp_read`) | capabilities `manage_fastmail`, `manage_calendar`; role check for openrouter (`qorqut_openrouter/operations.py:22`) and cloudflare (`operations.py:220`); override `whatsapp_send=signoff`; WhatsApp MCP only for ordubashy role + bound agent id (`qorqut_whatsapp/binding.py` `launch`) |
| atlas (global-worker, folder `marketing`) | yes | calendar 4, content 8, fastmail 20, paper 3 | Paper | capabilities `manage_calendar`, `manage_fastmail`; overrides allow content_* and calendar_* |
| folio (global-worker) | yes | fastmail 20, paper 3 | Paper | `manage_fastmail` |
| sentinel (global-worker) | yes | fastmail 20, paper 3 | Paper | `manage_fastmail` |
| harbor (global-worker) | yes | fastmail 4 (read), paper 3 | Paper | `manage_fastmail`; overrides deny 16 fastmail write tools |
| cedar (global-worker) | yes | paper 3 | Paper | — |
| meter (global-worker) | yes | paper 3 | Paper | — |
| scout (global-worker) | no | reads: fastmail 8, paper 1 | Paper launcher present | `manage_fastmail` |
| compass (global-worker) | no | reads: paper 1 | Paper launcher present | — |
| lens (global-worker) | no | reads: paper 1 | Paper launcher present | — |
| learning-applier | no | reads: paper 1 | none | — |

No agent has a `treg_*` tool. Only Ordubashy has telegram, whatsapp, openrouter and cloudflare tools. Every agent except
the Learning Applier has Paper's own tool server attached (folder `integrations/outreach-paper`; child `email-outreach
serve-mcp` processes of the agents' `claude` processes, read with `ps`). The tools that server exposes were not listed.

### A5. Folders and the new registry

- `<inst>/extensions/`: `paper/` (755, holds empty `agents/` 700), `telegram/` (700). No `extension.yaml` in either (find, read).
- `<inst>/private/`: `fastmail-admin-token`, `google-calendar-desktop-client.json`, `qorqbot-distribution/` (holds a desktop OAuth client file), `retired-calendar-connections/`, `whatsapp/`, `whatsapp-personal/`, `whatsapp-personal-send.key`. No `private/extensions/`.
- Registry: `extension_registry.discover` is documented as reading files only (`live/…/qorqut/extension_registry.py:4-6,123-129`). I ran it in a throwaway process with the live interpreter (`-I -B`, cwd in scratch) and a stub paths object. Roots: built-in `live/src/qorqut-code/extensions`, downloaded `<inst>/extensions`. Result: `()` (no folder found); platform `linux`. No `extension.yaml` exists anywhere in the live release outside tests (find). The registry's `sync` (which writes) was not run. Its docstring says today's extensions "are not seen" (`extension_registry.py:12-13`). Live `extensions` table: 0 rows.

### A6. System units that belong to an extension

| Unit | State | Belongs to | Directives seen (values that could be secret not printed) |
| --- | --- | --- | --- |
| `qorqbot-pr11-full.service` | active | core; runs the WhatsApp receiver and Telegram poller as children (cgroup read) | `EnvironmentFile=<inst>/config/dashboard-1096.env`, `BindPaths=<inst>:~/qorqut-v1.2`, `ExecStart=live/venv/bin/python -I -B -m qorqut.service … --extensions-config …/config/extensions.json --token-file … --component …` |
| `qorqbot-1096-agent-supervisor.service` | active | core | `EnvironmentFile=` same, `ExecStart=… -m qorqut.bootstrap.supervisor --config …/config/installation.json` |
| `bazarlyk-email-engine.service` | active | email engine (Fastmail) | `User=qorqut-mail`, effective `ExecStart=/opt/qorqut-email/runtime/project-dbf217d/prepared/email-engine-venv/bin/python -I -m engine_email`, `WorkingDirectory=/opt/qorqut-email/runtime/project-dbf217d/prepared`; 12 drop-ins under `/etc/systemd/system/bazarlyk-email-engine.service.d/`, some not readable; Environment names `PATH`, `EMAIL_OUTLOOK_HEALTH_FILE`; `ConditionPathExists=~/qorqut/migrations/hetzner-20260914/CUTOVER_APPROVED` |
| `qorqut-outlook-browser.service` | active | email engine / Paper sending (Outlook Chrome) | `StateDirectory=qorqut-outlook-browser`, `LoadCredential=keyring-password:/etc/qorqut-email/outlook-browser-keyring-password`, `ExecStart=/usr/bin/python3 -I /opt/qorqut-browser-desktop/desktop_session.py run /etc/qorqut-browser-desktops/outlook.json --sibling …ordubashy.json --sibling …marketing.json` |
| `qorqut-outlook-watchdog.service` + `.timer` (30 s) | timer active | email engine | `ExecStart=/usr/bin/python3 -I /opt/qorqut-email/runtime/public-44890e7/prepared/src/email-engine/tools/outlook_watchdog/watchdog.py`, `BindReadOnlyPaths=~/.local/state/qorqut/telegram:/run/qorqut-outlook-watchdog-notify` (uses Telegram's notify socket) |
| `qorqut-email-backup.service` + `.timer` (daily) | timer active | email engine | `User=root`, `ExecStart=/usr/bin/python3 -I -S /etc/qorqut-email/backup.py`, `ReadWritePaths=/var/lib/qorqut-email-recovery/backups /var/lib/qorqut-email` |
| `qorqut-wa-cb198013b54d.service` | disabled, inactive | WhatsApp (old unit) | `ExecStart=<inst>/runtime/connectors/whatsapp-personal/6614119d…/whatsapp-personal serve --data-dir …/private/whatsapp-personal --socket /run/qorqut-wa-cb198013b54d/read.sock --managed-send-socket … --managed-send-secret-file …/private/whatsapp-personal-send.key` |
| user `email-outreach-api.service` | active | Paper service | `EnvironmentFile=~/.config/bazarlyk/email-outreach/email-outreach.env`, effective `ExecStart=~/.local/share/paper/releases/7752a7e…/venv/bin/email-outreach serve-http --host 127.0.0.1 --port 8840`, `ReadWritePaths=~/.local/share/bazarlyk/email-outreach`, 2 drop-ins |
| user `email-outreach-worker.service` | active | Paper service | same, `… email-outreach worker` |
| user `paper-expired-recovery-20261031.*`, `paper-window-closed-recovery-20261031.*` | timers disabled | Paper | not opened |
| `qorqut-guacamole`, `qorqut-browser-gateway@…`, `qorqut-browser-isolated@…` (9 failed), `qorqut-business-browser@`, `qorqut-dashboard`, `qorqut-global-chat`, `qorqut-agent-supervisor`, `qorqbot-pr11-data-preview` | various | core / browsers, not an extension | not opened |

## Part B. What a fresh download carries

Linux archive `qorqbot-<v>-ubuntu24-x86_64.tar.gz`; Mac app (arm64, `macos-checks.yml`); Windows = a ZIP that wraps the
unchanged Linux archive for WSL2 (`windows_bundle.py:1-2,20`), so Windows carries exactly the Linux contents (read). A
native Windows build exists only on unpushed local branches (memory note; not opened).

| Extension | Linux | Mac | Windows (WSL) | Evidence |
| --- | --- | --- | --- | --- |
| treg | inside, selected at first start, idle until key | same | same | `prepare-local … --with-treg` (`release-checks.yml:74`, `macos-checks.yml:128`); `select_treg` (`native_launch.py:841-844`, called `:1074`) |
| OpenRouter | inside, selected, idle until key | same | same | `--with-openrouter`; `select_openrouter` (`native_launch.py:847-851`, `:1075`) |
| WhatsApp | inside (wheel with compiled helper), selected at first start, dormant until Ordubashy's `whatsapp_setup` | inside (helper built `--target macos-arm64`) | same as Linux | `release-checks.yml:64-74`; `macos-checks.yml:124-128`; `native_launch.py:866` `select_whatsapp`, `initialize` writes an initial selection with the WhatsApp factory |
| Google Calendar | inside (wheel), **not selected**; selected by the terminal command `./qorqbot calendar-connect` | same (not checked whether the Mac app exposes the command) | same | `--with-google-calendar`; `native_launch.py:1083-1093` |
| Telegram | absent from the app; a separate bundle built in release qualification and kept 14 days as a CI artifact; installed from a terminal | not built for Mac | Linux bundle | `runtime_source.py:74` `HOST_OPTIONAL_EXTENSIONS`; `release-checks.yml:85-93,141-150`; `native_extension.py:21` |
| Fastmail | same as Telegram (with icalendar, python-dateutil, tzdata wheels) | not built for Mac | Linux bundle | `release-checks.yml:97-103`; `native_extension.py:21` |
| Email engine | absent (forbidden in default package) | absent | absent | `runtime_source.py:115-119` `PAYLOAD_GROUPS` (`email-engine`) |
| Paper | absent (forbidden) | absent | absent | `PAYLOAD_GROUPS` `paper`; not in this repository |
| Content, content-library | absent (forbidden) | absent | absent | `PAYLOAD_GROUPS` `content` |
| Cloudflare helper | absent (forbidden) | absent | absent | `PAYLOAD_GROUPS` `cloudflare` |

Where the shipped list is written (read):
- `tools/distribution/native_launch.py:818-823` `TREG_FACTORY`, `OPENROUTER_FACTORY`, `WHATSAPP_FACTORY`, `GOOGLE_CALENDAR_FACTORY`, `BUNDLED_FACTORIES`.
- `tools/distribution/native_extension.py:21` `FACTORIES` (fastmail, telegram).
- `tools/distribution/extension_names.py:65` `shipped_factories()` = union of the two above.
- `tools/distribution/runtime_source.py:74` `HOST_OPTIONAL_EXTENSIONS`; `:100-103` `REQUIRED_RUNTIME_ASSETS` entries for google-calendar, treg, openrouter, whatsapp; `:115-119` `PAYLOAD_GROUPS` (telegram, cloudflare, fastmail, paper, email-engine, content).
- `tools/prepare-local.py:5-49,486-492` the four `--with-*` flags; `native_build.py:205-234` WhatsApp helper check.
- `tools/distribution/native_update.py:187-189` the update's accepted factories (same four, written again by hand).
- `qorqut/connectors.py:19-23,47` hand-written cards for openrouter, treg, whatsapp; `KEYED = {openrouter, treg}`.
- `qorqut/agentic/upgrade.py:253` `SELECTION_IDS` (ten ids incl. content, paper, fastmail, telegram, whatsapp, google_calendar, treg, openrouter).

First run and onboarding (read):
- Tour step `connect-overview` says "Start with treg … Add your key in Settings under Extensions." (`dashboard/js/onboarding.js:55,59`).
- Ordubashy's guide lists OpenRouter, treg and WhatsApp on Connections and says he runs `whatsapp_setup` when the owner asks (`qorqut/bootstrap/qorqbot_guide.py:126,141-144`).
- Retired connector steps are skipped to the browser step (`dashboard/js/onboarding-plan.js:39-40`).
- No other extension step was found in `onboarding.js`, `onboarding-plan.js`, `setup-notice.js` (grep).

Index of downloadable extensions: none in any release. No workflow step names `extension_index` (grep of `.github/`);
`native_build.py` does not write `extensions-index.json`; contract says no release carries one (`EXTENSION-CONTRACT.md:550`).

## Part C. What changes for an installation when an extension is converted

What the code does today (ref unless said):

| Situation | What happens | Evidence |
| --- | --- | --- |
| Start with a selected factory whose package is not installed | start refused: "Selected extension … is not installed or has no such factory" | `qorqut/extensions.py:698-700` |
| Start with a contract folder whose id is also in `config/extensions.json` | the folder is refused (`needs_attention`) | `extension_registry.py:150-151` |
| Download update (`./qorqbot update`) with any selected factory outside the four bundled ones (so Fastmail, Telegram, or the add-ons kept outside this repository) | update refused | `native_update.py:186-189` |
| Download update with an unfinished bundle install | refused | `native_launch.py:923-926` |
| Download start: WhatsApp not yet selected and helper shipped | runs the offline installer `qorqut.bootstrap.extension_install --factory qorqut_whatsapp…` to adopt guidance and select it | `native_launch.py:866-898` |
| Store upgrade (`qorqut.migration.upgrade`) | composes the schema from the selection in `--extensions-config`; transforms `installed_extensions`, `extension_deliveries` in the chain | `migration/upgrade.py:55-64,198-212` |
| Download update check | opens the store read-only with the instance's selection and the recorded extension tables | `bootstrap/native_update_check.py:72-80` |
| Instruction update | refuses a recorded `selected_extensions` id outside `SELECTION_IDS` | `agentic/upgrade.py:253-266` |

Places where a one-time carry-over could run (read as existing hooks; choice not made here):
1. Native launcher `initialize`, before admission and on every start (joined: `migrate_treg` at `native_launch.py:735-737,753`).
2. Store upgrade chain `migration/upgrade.py` `TRANSFORMS` (`:64`).
3. Instruction update `agentic/upgrade.py` (selection record).
4. Service start: `service/runtime.py:444` `discover` then `ExtensionRegistry.sync`; joined adds `recorded_now()` so a start writes the status for a private folder that already exists (`joined extension_registry.py` diff in `070bc4ea`).

Joined branch treg carry-over (read, `joined …/native_launch.py:768-781,904-967`): moves `config/treg-key` into
`private/extensions/treg/setup.json` and the entry's `lookup_ceiling_usd` into `settings.json`, removes every
`qorqut_treg.extension:create` entry from `config/extensions.json`, deletes the old key file only once `setup.json` holds a
key. It runs only inside the native launcher. Joined `native_update.py:187-192` accepts the old treg factory.

Live and treg: no treg entry, no `config/treg-key`, no `qorqut_treg` package (A1). The live server is started by
`qorqut.service` from its unit and deployed by `cutover.sh`; neither calls the native launcher (unit ExecStart; grep of
`cutover.sh`). So **`migrate_treg` would not run on live, and would have nothing to carry if it did** (inferred from
those). At a deploy of the joined branch, treg's built-in folder (`extension.yaml`, `delivery: built-in`,
`requires.qorqbot: ">=1.7.0"`, `on_after_setup: [ordubashy, global-worker]`) would be in `src/qorqut-code/extensions/treg`
and found by `discover` (inferred). Live has no app version (`app_version` reads `QORQUT_FOLDER_ROOT`, not set in the
unit env; `extension_registry.py` `app_version`), so `requires.qorqbot` does not compare (contract `:194`) (inferred). It
would show `not_set_up`; its plugin part would be copied into the live agentic layer by `sync` (inferred, contract `:213`).

## Part D. The deploy side (`~/qorqbot-redeploy/`, scripts only)

| Step | Names an add-on by hand | What it does |
| --- | --- | --- |
| `build/prepare.sh:64-68` | Paper, Content, content-library | requires `extensions/{qorqut-paper,qorqut-content,content-library}` in `--addons-from` (default: live release's `instruction-export`); `--addon-wheels-from-source` accepts only these three |
| `build/prepare.sh:133-134` | Fastmail | `export-unified.py --with-fastmail` for `src` and `instruction-export` |
| `build/prepare.sh:139` | Telegram, WhatsApp, Google Calendar, OpenRouter, Fastmail | `pip wheel` list written by hand; **treg is not in it** |
| `build/prepare.sh:153-157` | (any) | copies every other wheel from the live release, which is how Paper, Content, content-library and Cloudflare helper reach the new release |
| `build/prepare.sh:158-163`, `build/whatsapp-wheel.py` | WhatsApp | `REDEPLOY_WHATSAPP_WHEEL` (live used `~/qorqbot-release-inputs/whatsapp/qorqut_whatsapp-0.1.0-py3-none-linux_x86_64.whl`, `live/build/built-with.json`) replaces the helper-less wheel |
| `build/prepare.sh:164,168` | (all) | `requirements.txt` copied from the live release and installed: a new package (treg) needs that file changed by hand (inferred) |
| `build/prepare.sh:170-180` | Paper, Content, content-library | copies their folders into `instruction-export/extensions/` and their entries into `SOURCE-MANIFEST.json` |
| `build/addons-wheels.py:21`, `build/export-addons.py:21-22,40` | Paper, Content, content-library | add-on wheel pins and export from the add-on sources kept outside this repository |
| `build/make-manifest.py:39-51` | add-ons, WhatsApp | records provenance of add-on wheels and the WhatsApp wheel |
| `deployment/cutover.sh:53,143,267,275`, `rollback.sh:137`, `open-check.py:58-119` | (selection) | pass `config/extensions.json` to the store upgrade and the open check |
| `tools/rehearse/make-addons-test.sh` | Paper, Content, content-library | rehearsal only |

Not in these scripts: the email engine (`/opt/qorqut-email/runtime/…`), the Paper service (`~/.local/share/paper/releases/…`),
the Outlook browser, and Telegram's or WhatsApp's private files. Cloudflare helper's wheel is carried, never rebuilt.

## Questions for the owner

1. Live holds two WhatsApp links (`private/whatsapp` in use, `private/whatsapp-personal` old, plus 3 code images and a disabled unit): carry only the one in use into `private/extensions/whatsapp/`, carry both, or leave the old one where it is.
2. Telegram keeps files in three places (`config/telegram.json`, `~/.config/qorqut/telegram/`, `<inst>/extensions/telegram/` and `~/.local/state/qorqut/telegram/`): move them all under `private/extensions/telegram/`, or leave the ones outside the installation folder where they are.
3. Paper's and the email engine's keys and data live outside the installation (`~/.config/bazarlyk`, `~/.local/share`, `/var/lib/qorqut-email`) and run as their own units: bring them under the installation's private part, or keep them as outside services the extension only points to.
4. Fastmail's CalDAV app password sits in `config/calendar.json` and email tokens sit in `dashboard-1096.env`: move them into `private/extensions/fastmail/`, or keep them where they are.
5. Paper's tables are `outreach_*` and `integration_*`: rename under `paper_`, give the extension another id, or keep the names as an exception (the contract allows none today).
6. Cloudflare helper's id `cloudflare_compat` and Google Calendar's id `google_calendar` do not prefix their tools (`cloudflare_*`, `calendar_*`): change the ids, change the tool names, or keep them.
7. Content is switched off on live yet Ordubashy and atlas still have content tools: should conversion keep that state as "off for every agent", or set it from the roles.
8. On live, should a converted extension's carry-over run in the redeploy scripts, in the store upgrade, or at service start (the native launcher does not run on live).

## Not checked

- The tools Paper's own tool server (`email-outreach serve-mcp`) and the WhatsApp helper's MCP expose; the content of `integrations/outreach-paper/mcp`.
- Tool lists of the 4 agents not running beyond their read operations; tool lists by role from the service.
- `/var/lib/qorqut-email`, `/etc/qorqut-email`, unreadable drop-ins of `bazarlyk-email-engine.service`, `/etc/qorqut-browser-desktops/*.json`.
- Where Content keeps its data on live; Cloudflare helper's instruction texts in the live layer.
- Whether the Mac app exposes `calendar-connect`; the native Windows branch.
- `qorqbot-redeploy/README.md`, `VERIFIED.md` (not scripts).
- Whether the joined branch changes `prepare.sh`-relevant export rules for treg's `code/` folder on a server release (only its download path was read).
- The registry's `sync` and anything that writes; no service tool was called.
