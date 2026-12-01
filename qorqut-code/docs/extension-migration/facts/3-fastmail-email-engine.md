# Facts 3: Fastmail and the email engine

Reference tree: `~/qorqbot-public/worktrees/extension-migration-ref` at `a2da9f62` (paths below are relative to it
unless absolute). Joined branch: `~/qorqbot-public/worktrees/extensions-joined` at `5a05f3ab`. Live: instance
`~/qorqbot-public/previews/pr11/full-instance` (inside the service it is bind-mounted at `~/qorqut-v1.2`,
`systemctl cat qorqbot-pr11-full.service`), release `~/qorqbot-releases/dev-555eb46`.
**R** = read (with `path:line`), **I** = inferred (with the ground).

Two things in this area:

- **Fastmail** (`extensions/qorqut-fastmail`): today's extension, a thin Qorqbot-side client. It holds no Fastmail
  credential and never talks to Fastmail for mail; it calls the email engine's HTTP API (R `extensions/qorqut-fastmail/README.md:49-51`).
  It does talk to Fastmail directly for one thing: CalDAV calendar (R `docs/CALENDAR.md:21-23` of the folder).
- **The email engine** (`services/email-engine`, Python package `engine_email`, distribution `qorqut-engine-email` 0.2.0):
  a separate HTTP service with its own SQLite ledger and workers. "This is a service with a send worker, not an agent
  plugin" (R `services/email-engine/README.md:5-6`). It serves Fastmail (`/fastmail/*`), Paper (`/integrations/*`, sender
  routes) and the Outlook web sender used by Paper (R `services/email-engine/engine_email/http.py:500-522`).

---

## 1. Identity

| Item | Fastmail | Email engine |
| --- | --- | --- |
| Id in code | `fastmail` (R `qorqut_fastmail/extension.py:34`) | none; not an extension |
| Folder | `extensions/qorqut-fastmail/` (top level, not `qorqut-code/extensions/`) | `services/email-engine/` |
| Python package | `qorqut_fastmail` | `engine_email` |
| Distribution, version | `qorqut-fastmail` 0.2.1 (R `extensions/qorqut-fastmail/pyproject.toml:8-9`) | `qorqut-engine-email` 0.2.0 (R `services/email-engine/pyproject.toml:8-9`) |
| Licence | PolyForm-Noncommercial-1.0.0, plus Apache-2.0 text (R `pyproject.toml:6-7` of each) | same |
| Factory | `qorqut_fastmail.extension:create` (R `qorqut_fastmail/extension.py:124`) | `python -m engine_email` (R `engine_email/__main__.py:16-30`) |

Contract checks (R `qorqut-code/docs/EXTENSION-CONTRACT.md:145-146`, `:505`, `:363`, `:388-391`):

| Rule | Result |
| --- | --- |
| Id `fastmail` has the allowed form | Passes (lowercase letters only) |
| Folder name equals id | **Fails**: folder is `qorqut-fastmail` (hyphen, prefix). Would be `extensions/fastmail/` |
| Package `qorqut_<id>` | Passes: `qorqut_fastmail` already. Must move under `code/` (R contract `:147`, `:566`) |
| Tools `<id>_...` | Pass: all 20 are `fastmail_*` (R `qorqut_fastmail/operations.py:71-124`) |
| Tables `<id>_...` | No Qorqbot tables (R `qorqut_fastmail/extension.py:5-6`, `README.md:50`). Engine tables are in the engine's own database, not Qorqbot's, so the rule does not apply to them (I: `engine_email/store.py:58-144`, `EMAIL_DATABASE` setting) |
| Other names carrying the id | Global capability `manage_fastmail` (R `operations.py:29`); background program `fastmail.account_mutation` (R `operations.py:30`); agentic package `imported-fastmail-metadata` (R `qorqut-code/app/qorqut/agentic/installation.py:40`); Signoff resource type `fastmail_account` (R `qorqut_fastmail/assets/fastmail.js:4`); note reference prefix `fastmail:<account>:<id>` (R provider guide `fastmail.md:41`); chat reference reader `'fastmail'` (R `assets/fastmail.js`, last line); calendar provider `fastmail` (R `extension.py:63`); asset route `/extensions/fastmail/assets/` (R `qorqut-code/docs/EXTENSIONS.md:33-34`). None of these is a contract name form; whether each stays is open (see questions) |
| Name rule (b), core names starting `fastmail_` | None found on live: no table, view, trigger or index name contains `mail` (R live `operations.sqlite3` `sqlite_master`, query by name) |
| Distribution names used by core | `qorqut-` + id is assumed in `native_extension.py:308-309` (`by_name.get('qorqut-' + value['id'])`) and `qorqut/agentic/installed_sources.py:14` (`"qorqut-" + source_id`) |

## 2. Code part: what it declares

`Fastmail(Extension)` overrides these parts (R `qorqut_fastmail/extension.py:59-96`). The contract loader accepts only
`catalog`, `install`, `services`, `setup_handler`, `tables` (R `qorqut-code/app/qorqut/extension_registry.py:179`); any other
own part refuses the folder with "Its code uses …, which this version of Qorqbot does not take from an extension yet"
(R `extension_registry.py:180`, `:268-272`, `:320-321`). The joined branch has the same set (R joined
`extension_registry.py:179`).

| Part | What Fastmail gives | Contract loader, `dev` and joined |
| --- | --- | --- |
| `catalog()` | 20 `CatalogEntry`, 8 reads + 12 mutations, 3 marked Signoff (R `extension.py:59-60`, `operations.py:131-134`) | Accepted (R `extension_registry.py:179`, `:323`) |
| `install(runtime)` | Registers 20 descriptors on `runtime.registry`; registers durable program `fastmail.account_mutation` on `runtime.programs` (queue `email`, capability `manage_fastmail`); sets `runtime.application.fastmail` (R `extension.py:91-96`, `program.py:158-165`) | Accepted as a part. Descriptors go through the collecting view (R `extension_registry.py:413-423`, `:447`). `runtime.programs` and `runtime.application` pass straight to the real runtime through `__getattr__` (R `:421-422`); programs are still open at that point (R `service/runtime.py:239-240`, `:793`) (I: would register, not tested) |
| `calendar_providers()` | `CalendarProvider("fastmail", FastmailCalendar)` (R `extension.py:62-63`) | **Refused** (not in `CONTRACT_PARTS`) |
| `global_capabilities()` | `manage_fastmail` (R `extension.py:65-66`) | **Refused**. Without it the capability on descriptors and the program is unknown (I: `agents/models.py:33` keeps it only as a stored value) |
| `policy_rules()` | `sending_policy` for the 3 sends: Signoff always, even over an `allow` override; `deny` still denies; non-global scope denies (R `extension.py:40-43`, `:68-69`) | **Refused** |
| `global_discovery_operations()` | the 3 sends (R `extension.py:71-72`; used at `agents/resolver.py:96`) | **Refused** |
| `signoff_outcomes()` | `email_outcome`: card stage queued/sending/reconciling/submitted/failed/unconfirmed from the job and engine receipt (R `outcome.py:1-32`) | **Refused** |
| `operation_guidance()` | provider guide rendered into an agent's start context when it has any available `fastmail_*` tool (R `extension.py:46-47`, `:77-78`; `agents/resolver.py:830-834`) | **Refused** |
| `assets()` | `fastmail.js` (Signoff email renderer via core `registerSignoffRenderer`; chat mail reader via core `registerConversationReferenceReader`), `fastmail.css` (R `extension.py:80-81`; `dashboard/js/signoffs.js:318-324`; `dashboard/js/conversation.js:246-252`) | **Refused**. Contract rule 13 allows dashboard files "such as how its approval card looks" (R contract `:411-412`) but it is not built (I: `assets` absent from `CONTRACT_PARTS`) |
| `owner_routes()` | 3 POST routes `/root/extensions/fastmail/operations/{capabilities_get,message_get,thread_get}` for the owner's chat mail reader (R `extension.py:35`, `:83-85`, `:109-121`) | **Refused** |
| `error_statuses()` | `account_mismatch` 409, `request_conflict` 409, `sender_identity_denied` 403 (R `extension.py:37`, `:87-88`) | **Refused** |
| `route_client()` (own method, not an `Extension` part) | Paper finds the extension by id in `runtime.extensions` and calls it (R private `extensions/qorqut-paper/qorqut_paper/provider.py:12-29`) | Not checked by loader (own method) (R `_unused_parts` only looks at `Extension` members, `extension_registry.py:268-272`). Whether a contract extension is reachable through `runtime.extensions` was not checked |
| Factory with configuration | `create(config=None)` validates `engine_url`, `admin_token_file`, `account_id`; `None` raises `invalid_installation` (R `extension.py:124-127`, `config.py:73-82`) | **Fails**: the contract runs the factory with no argument (R `extension_registry.py:316`), so the call raises and the folder is refused as a fault (R `:330-331`) (I) |
| `services()`, `setup_handler()`, `tables()` | none | – |
| Workers / pollers | none in Qorqbot; the durable program runs on the core job runner, queue `email` (R `program.py:164`; `qorqut-code/app/qorqut/background/README.md:64-67`) | – |
| Command-line entry points | `python -m qorqut_fastmail.calendar_connect` (terminal, saves a CalDAV connection) (R folder `docs/CALENDAR.md:14-23`); `python -m qorqut_fastmail.export` (offline legacy-mail export) (R `docs/LEGACY-MAIL.md:28-30`) | Contract rule 5: no tool for setting itself up (R contract `:370-371`); a terminal helper is not mentioned |
| Tool server attached to an agent | none (tools go through Qorqbot's registry) | Fits rule 2 (R contract `:365-366`) |
| Manifest `extension.yaml`, plugin part | none | Required (R contract `:161-166`) |

## 3. Tools

20 tools (R `operations.py:71-124`, `docs/OPERATIONS.md:25-44`).

| Group | Names | Mode today |
| --- | --- | --- |
| Reads (8) | `fastmail_capabilities_get`, `_identities_list`, `_folders_list`, `_messages_search`, `_message_get`, `_thread_get`, `_attachment_get`, `_receipt_get` | `allow` (R `operations.py:247`) |
| Mutations, no send (9) | `fastmail_message_update`, `_message_delete`, `_folder_create`, `_folder_update`, `_folder_delete`, `_draft_create`, `_draft_update`, `_vacation_set`, `_masked_email_set` | `allow`, one durable job each, no Signoff (R `operations.py:253`; `docs/OPERATIONS.md:21-23`) |
| Sends (3) | `fastmail_send`, `fastmail_reply`, `fastmail_forward` | **Held for the owner**: `default_mode="signoff"`, editable `subject`/`body`, `allow` override cannot skip (R `operations.py:125`, `:252-255`; `extension.py:40-43`) |

Contract rule 3 (sends held by default) matches; the "no override can skip" part is today `policy_rules`, which is refused (see 2).

Who gets them: every tool needs the Global capability `manage_fastmail` in the agent profile's
`scope.global_capabilities`, Global scope, and the caller must be the owner, the configured Ordubashy or "an authorized
global worker" (R `docs/OPERATIONS.md:18-21`; `operations.py:161-184`). It is a per-agent profile grant, not a role
default or switch (R live `agent_profiles.profile_json`; no role default names `fastmail_` R `git grep fastmail_` over
`qorqut-agentic`). Argument aliases for two tools are written in core (R `qorqut-code/app/qorqut/transport/mcp.py:144-145`).

Live agents with `manage_fastmail` (R live `operations.sqlite3` `agent_profiles`, 15 rows, read by `scope` only):

| Agent | Role | Status | `manage_fastmail` | Names `fastmail` in its `tool_policy` |
| --- | --- | --- | --- | --- |
| ordubashy | ordubashy | active | yes | no |
| atlas | global-worker | active | yes | yes |
| scout | global-worker | active | yes | no |
| sentinel | global-worker | active | yes | yes |
| folio | global-worker | active | yes | yes |
| harbor | global-worker | active | yes | yes |
| learning-applier, lens, meter, compass, cedar, founder (retired), aurora, two ordubashy trials (inactive) | – | – | no | no |

## 4. Set-up today

Three separate pieces, all by hand or terminal.

| Piece | How | Stored (live) | Mode |
| --- | --- | --- | --- |
| Selection + engine address | Entry `{"factory": "qorqut_fastmail.extension:create", "config": {"engine_url", "admin_token_file"[, "account_id"]}}` in `config/extensions.json` (R `qorqut-code/docs/EXTENSIONS.md:11-13`; `config.py:4-13`). Downloads: written by `./qorqbot extension-install … --config FILE` (R `tools/distribution/native_extension.py:318-345`) | `config/extensions.json` (1480 B). Fastmail entry has `engine_url` = `http://<private address>:8835` and `admin_token_file` = `~/qorqut-v1.2/private/fastmail-admin-token`; no `account_id` (R, keys and these two path values only) | 0600 |
| Engine administration token (Qorqbot side) | Hand-written file, at least 32 ASCII chars, no group/world bits, no symlink; read at first use only (R `config.py:15-35`) | `private/fastmail-admin-token`, 65 B | 0600 |
| Fastmail API token (engine side) | `FASTMAIL_API_TOKEN` in the engine's environment file; plus `EMAIL_ADMIN_TOKEN`, `EMAIL_READ_TOKEN`, `EMAIL_SEND_TOKEN` (R `services/email-engine/docs/CONFIGURATION.md:9-17`) | `/etc/qorqut-email/email-engine.env`, `/etc/qorqut-email/settings-admin.env` (R `systemctl show -p EnvironmentFiles`) | dir `/etc/qorqut-email` 0750 root:qorqut-mail; files not readable to me |
| Fastmail CalDAV | Terminal: `python -m qorqut_fastmail.calendar_connect --name … --config …` asks login email, app password, identities (R folder `docs/CALENDAR.md:14-23`) | `config/calendar.json` (242 B), one connection, `provider: fastmail`, keys `app_password, identities, provider, username` (R keys only) | 0600 |

No environment variable of Qorqbot carries Fastmail (I: `config.py:1-13` lists only the selection entry; no
`os.environ` read in `qorqut_fastmail/` R `grep`). No card, no Ordubashy tool: Ordubashy's onboarding text says Fastmail
"cannot be added from a conversation" (R `qorqut-agentic/.../agentic-management/instructions/onboarding-connect-tools.md:53-54`).

Contract kind: the values are an address and a secret token, so `key` with `setup.fields` (e.g. engine address, token)
fits the form (I from contract `:198`, `:207`); `key` is built on `dev` with the card and on joined with Ordubashy's
hand-in (R contract `:546`; joined contract diff "`key` … or Ordubashy hands them in"). The CalDAV app password is a
second key for a different service; the engine's own Fastmail token is outside Qorqbot. Which values become set-up
fields is open (questions).

## 5. Data and processes

**Fastmail, in Qorqbot's database**: no tables of its own (R `extension.py:5-6`). It uses core tables through core code:
`signoffs` (operation `fastmail_*`), `jobs` (kind `fastmail.account_mutation`). Live counts (R `operations.sqlite3`, counts only):

| Rows | Count |
| --- | --- |
| `signoffs` `fastmail_reply` | 363 (292 applied, 48 rejected, 22 conflicted, 1 failed), 2026-10-30 to 2026-11-28 |
| `signoffs` `fastmail_send` | 50 (23 applied, 19 rejected, 8 conflicted) |
| `signoffs` `fastmail_forward` | 4 |
| Pending or approved `fastmail_*` Signoffs | 0 |
| `jobs` `fastmail.account_mutation` | 1149 (1130 succeeded, 19 failed), last 2026-11-28 23:50 UTC; open ones 0 |
| Rows with `"fastmail:` note references | 506 (`thread_messages` 498, `action_logs` 6, `timeline_entries` 2) |
| Legacy core mail: `signoffs` `email_reply`/`email_send`/`account_email_reply` | 75, last 2026-10-28 |
| Legacy `jobs` `email.*` (`sync`, `owner_sync`, `configure`, `account_mutation`, `scoped_mutation`, `attachment`) and `platform.fastmail_batch` | ~95,500, last 2026-10-28 |
| `inbox_events` `source_type = email_conversations` | 1401, last 2026-10-28 |
| Tables `email_*` | none on live (R `sqlite_master` name search) |

**Fastmail files on the live instance** (R `ls`/`find`, sizes, modes; no contents):

| Path (under instance) | Size | Mode |
| --- | --- | --- |
| `private/fastmail-admin-token` | 65 B | 0600 |
| `config/extensions.json` (one entry of 8) | 1480 B | 0600 |
| `config/calendar.json` (Fastmail CalDAV connection) | 242 B | 0600 |
| `operations/agentic/plugins/imported-fastmail-metadata/agentic.yaml` | 34108 B | 0644 |
| `…/imported-fastmail-metadata/native/qorqut_fastmail/resources/email-management/providers/fastmail.md` | 8145 B | 0644 |
| `…/imported-fastmail-metadata/native/qorqut_fastmail/resources/index.json` | 264 B | 0644 |
| `…/imported-fastmail-metadata/native/docs/{OPERATIONS,CALENDAR,LEGACY-MAIL}.md` | 7739, 2028, 5066 B | 0644 |
| `…/imported-fastmail-metadata/native/extracted/qorqut_fastmail/{operations.py,extension.py}/*.json` | 20367, 1114, 378 B | 0644 |
| `operations/agentic/packages/imported-fastmail-metadata/` | dir | 0700 |
| `operations/agentic/plugins/imported-email-management/guidance/email/inboxes/fastmail.md` (owner's inbox note, Email Management's) | 1738 B | 0644 |
| `state/v12-app-updates/v12-fastmail-discovery-5d0112c.json` (old update record) | 10615 B | 0600 |
| Release: `~/qorqbot-releases/dev-555eb46/wheels/qorqut_fastmail-0.2.1-py3-none-any.whl` (52269 B), installed in `…/venv/lib/python3.12/site-packages/qorqut_fastmail` | – | 0644 |

Agents' own work files that name Fastmail (reports, scratch, a retired `bazarlyk-role-fastmail-account` skill folder
under `operations/agents/<id>/`) exist (R `find`); they are agent data, not the extension's.

**Email engine, its own data** (not in Qorqbot's database):

| Item | Fact |
| --- | --- |
| Database | One SQLite file at `EMAIL_DATABASE` with a `.lock` beside it (R `engine_email/__main__.py:22-25`). Tables (R `engine_email/store.py:58-144`): `email_engine_metadata, managed_mailboxes, mailbox_setting_requests, mailbox_bindings, outreach_routes, outreach_route_requests, provider_binding, outlook_provider_binding, address_bindings, messages, folders, mailbox_sync, sends, sender_bindings, sender_reservations, external_sender_sends, history_outbox, account_operations, integration_intents, integration_stops, integration_handoffs, integration_cancellations, message_correlations, correlation_cursor`; plus `outlook_web_sends` (R `outlook_web.py:110`), `outlook_collection_*` ×5 (R `outlook_collection.py:61-75`) |
| Encrypted history archive | Separate SQLite (`private_history_binding, events, collection, observed_messages, observed_metadata, external_history_*`) (R `engine_email/history.py:39-162`) |
| Live paths | `/var/lib/qorqut-email` (0700 qorqut-mail, not readable to me); backups `/var/lib/qorqut-email-recovery` (0700 root) with a `history-private.pem` (R backup unit `InaccessiblePaths`); config `/etc/qorqut-email/` (0750 root:qorqut-mail); code `/opt/qorqut-email/` (1.5 GB: `releases/` 20 old builds, `runtime/` 11 builds, `outlook-browser/`, `outlook-watchdog/`, `browser-runtime/`) |
| Row counts on live | **Not checked** (database not readable to the login user) |

**Engine process on the owner's server** (R `systemctl cat`/`show`, directive names; secrets none printed):

| Unit | Fact |
| --- | --- |
| `bazarlyk-email-engine.service` (system, enabled, running since 2026-11-26 11:59 UTC, 0 restarts) | `User=qorqut-mail` (uid 996), `UMask=0077`, `Restart=on-failure`, `RestartSec=10`, `TimeoutStopSec=60`, `SendSIGKILL=no`; `EnvironmentFile=/etc/qorqut-email/email-engine.env` and `/etc/qorqut-email/settings-admin.env`; `ConditionPathExists=~/qorqut/migrations/hetzner-20260914/CUTOVER_APPROVED`. Base file plus 11 drop-ins stacked over time; the effective `ExecStart` is `/opt/qorqut-email/runtime/project-dbf217d/prepared/email-engine-venv/bin/python -I -m engine_email` (drop-in `zzzzzzzzzzz-runtime.conf`). Drop-in `zz-global-outreach.conf` is root-only 0600, not read (it is where `User` and the env file most likely come from, I: base unit says `User=<login user>` and a missing env file) |
| Listen | `<private address>:8835` (private network address) (R `ss -ltn`; default port 8835 R `__main__.py:28`; bind refused unless loopback or 100.64/10 R `__main__.py:17-20`) |
| Build | `SOURCE-MANIFEST.json`: branch `v1.3/paper-delivery-engine-stage-20261030`, commit `dbf217d3`, subdirectory `services/email-engine`, built 2026-11-23 by the engine's own `tools/release/prepare.py` layout (BUILD-RECEIPT, requirements.lock, Node v22.22.0, playwright-core 1.63.0) (R keys/values of those two non-private receipts). Its `engine_email` files equal `dev`'s except `RELEASE-LICENSES.json` (R `diff -rq`) |
| `qorqut-email-backup.timer` / `.service` | Daily 03:20 UTC, root, backs up the engine ledger and encrypted archive with `/etc/qorqut-email/backup.py` (R unit text) |
| `qorqut-outlook-browser.service`, `qorqut-outlook-watchdog.timer/.service` | Paper's Outlook sending browser and its watchdog; unit sources ship in `services/email-engine/deploy/` and `tools/outlook_watchdog/` (R `git ls-files`). Not Fastmail's |
| User units `email-outreach-api.service`, `email-outreach-worker.service` | Paper's outreach service (enabled) (R `systemctl --user list-unit-files`); talks to the engine's `/integrations/*` (I: engine `README.md:172-185`) |

Engine workers (R `README.md:95-99`, `docs/CONFIGURATION.md:17-20`): one polling sync loop (`EMAIL_SYNC_SECONDS`,
default 120 s; idle without `EMAIL_MAILBOXES_FILE`), a send worker, a reconciliation loop, optional Outlook collection;
"No … agent waking … webhook infrastructure".

Platforms: the engine is in no download. `runtime_source.py` excludes the `email-engine` family and the import root
`engine_email` (R `qorqut-code/tools/distribution/runtime_source.py:40-50`); it is exported only with `--with-fastmail`
(R `qorqut-code/tools/export-unified.py:34`, `:45`) and prepared only by `prepare-local.py --with-fastmail` into
`email-engine-venv`, configured and started by nobody (R `qorqut-code/tools/prepare-local.py:28-33`, `:412-428`;
`qorqut-code/docs/INSTALLATION.md:157-163`). Downloads say Fastmail "requires your separately configured email engine
URL and private token file" (R `qorqut-code/docs/distribution/README.md:119-121`). So a Mac or Windows installation has
no engine and no way in the product to get one (I from the above; no Mac/Windows engine code R `git grep`). The engine
uses `fcntl` (R `__main__.py:3`, `:24-26`), which native Windows lacks (I); Windows Qorqbot runs inside WSL Linux
(R contract `:193`).

## 6. Agent text

| Text | Path | Tokens | Who gets it, how |
| --- | --- | --- | --- |
| Fastmail provider guide | `qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/fastmail/qorqut_fastmail/resources/email-management/providers/fastmail.md` (listed `source-instructions/index.json:41-42`; resource index `extensions/qorqut-fastmail/qorqut_fastmail/resources/index.json`) | 2036 | Imported into agentic package `imported-fastmail-metadata` when the extension is selected (R `agentic/installation.py:40`, `:107-112`); injected once into the start context of any agent with an available `fastmail_*` tool through `operation_guidance` (R `extension.py:46-47`, `:77-78`; `agents/resolver.py:830-834`). On live: 6 agents (section 3) (I) |
| Tool descriptions | 27 entries with source `extensions/qorqut-fastmail/qorqut_fastmail/operations.py` in `…/operations/tool-instructions/index.json` (e.g. `:1390-1401`), text in `messages.json` | 598 | With each tool's listing (R `operations.py:15`, `instruction_text(...)`) |
| Email Management skill (core, provider-neutral) | `…/source-instructions/email/` (`plugin.yaml` 120, `rules.yaml` 79, `skills/email-management/SKILL.md` 626, `instance-template/instructions.md` 1252, `instance-template/SKILL.md` 556, `inboxes/README.md` 499, `providers/README.md` 806, `tools.yaml` 2, `schemas/config.schema.json` 34 tokens) | 3974 | Core plugin `email-management` granted per agent (live: 9 profiles hold it, R `agent_profiles.plugins`). Not Fastmail's; it names provider tools only generally (R `dependencies/email-management/README.md:11`, `:41`, `:88-90`) |
| Owner's inbox note for the account | live `operations/agentic/plugins/imported-email-management/guidance/email/inboxes/fastmail.md` | 434 | Part of Email Management's instance files (I: folder name) |

Hooks, nudges, tool-result notes for Fastmail: none (R `git grep -i fastmail` over `qorqut-code/app/qorqut` shows no hook
or nudge code; the only start-time text is `operation_guidance`, written in core at `agents/resolver.py:830-834`). Under
the contract the guide would become a skill whose `read_for` covers `fastmail_*`, gated by the skill-read gate (R contract
`:217-225`).

## 7. Core entanglement

Files outside `extensions/qorqut-fastmail/` that name Fastmail or the engine by hand (R `git grep -n -i`):

| Path:line | What it does |
| --- | --- |
| `qorqut-code/app/qorqut/agentic/installation.py:32` | `SOURCES["fastmail"] = "qorqut-fastmail"` source component |
| `qorqut-code/app/qorqut/agentic/installation.py:40` | `OPTIONAL["fastmail"]`: source, package `imported-fastmail-metadata`, binding `("extension","fastmail")` |
| `qorqut-code/app/qorqut/agentic/installation.py:107`, `:239` | Connector loop and installed-source check naming `fastmail` |
| `qorqut-code/app/qorqut/agentic/installed_sources.py:8`, `:14` | `CONNECTORS` includes `fastmail`; distribution `qorqut-` + id |
| `qorqut-code/app/qorqut/agentic/inventory.py:16`, `:773-786`, `:852`, `:864`, `:874` | Source ids, file lists of `qorqut_fastmail/operations.py`, `extension.py`, `resources/index.json` |
| `qorqut-code/app/qorqut/agentic/text.py:22`, `:93` | Resource index path and package lookup for `fastmail` |
| `qorqut-code/app/qorqut/agentic/upgrade.py:253` | `SELECTION_IDS` includes `fastmail` |
| `qorqut-code/app/qorqut/agents/models.py:33` | `KNOWN_OPTIONAL_CAPABILITIES = {"manage_fastmail"}` kept in stored profiles |
| `qorqut-code/app/qorqut/transport/mcp.py:144-145` | Argument aliases for `fastmail_messages_search`, `fastmail_reply` |
| `qorqut-code/app/qorqut/bootstrap/email_guidance.py:29` | Old template contract listing `providers/fastmail.md` |
| `qorqut-code/app/qorqut/calendar/{providers.py:4,operations.py:57,connect.py:4}`, `extensions.py:132` | Docstrings naming the `fastmail` calendar type |
| `qorqut-code/app/qorqut/domains/owner_inputs.py:74` | Description text mentioning "fastmail" |
| `qorqut-code/app/tools/check_installed_host.py:11-13`, `:49`, `:53` | Receipt check: `fastmail` → `email-engine`, `qorqut-fastmail`, `email-engine-venv` |
| `qorqut-code/app/tools/rehearse_agentic_install.py:76`, `:290-299` | Rehearsal selects and deselects Fastmail |
| `qorqut-code/tools/prepare-local.py:4-33`, `:96-114`, `:153-210`, `:399-428`, `:470`, `:484-519` | `--with-fastmail`: builds the wheel, engine venv, applies `constraints.txt` |
| `qorqut-code/tools/export-unified.py:34-115` | `--with-fastmail` exports `extensions/qorqut-fastmail` and `services/email-engine` |
| `qorqut-code/tools/distribution/native_extension.py:21` | `FACTORIES` = fastmail, telegram (bundle installer) |
| `qorqut-code/tools/distribution/extension_bundle.py:33-35` | Builder accepts only ids in `FACTORIES` |
| `qorqut-code/tools/distribution/check_optional_extensions.py:35-36`, `:126-134`; `check_optional_extensions_probe.py:46` | Bundle acceptance with a synthetic token and config |
| `qorqut-code/tools/distribution/runtime_source.py:41`, `:43`, `:49`, `:74`, `:116-117` | Excludes fastmail and email-engine from downloads |
| `qorqut-code/tools/distribution/extension_names.py:66-68`, `:88` | Names rule uses `native_extension.FACTORIES` |
| `qorqut-code/tools/distribution/native_update.py:186-190` | Refuses an update when a non-bundled factory is selected |
| `qorqut-code/tools/ci/changes.py:84-85` | CI selection: changes under either folder run the `fastmail` checks |
| `.github/workflows/release-checks.yml:21`, `:61`, `:96-104`, `:138` | Builds and qualifies `fastmail.tar.gz` |
| `.github/workflows/macos-checks.yml:118` | Exports with `--with-fastmail` |
| `qorqut-code/app/tools/browser/desktops/qorqut-outlook-browser.service.example:18` | `/etc/qorqut-email/…` (Outlook, Paper's) |
| `qorqut-agentic/.../agentic-management/instructions/onboarding-connect-tools.md:53-54` | Ordubashy told Fastmail cannot be added from a conversation |
| `qorqut-agentic/.../source-instructions/index.json:41-42`; `tool-instructions/index.json` (27 entries), `messages.json` | Agent text kept away from the code |
| Docs: `qorqut-code/docs/{EXTENSIONS.md:7-13,35-41, INSTALLATION.md:53-163, EMAIL-OWNERSHIP.md, CALENDAR.md, REPOSITORIES.md, INSTALLED-TOOLING.md, distribution/*.md}`, `qorqut-code/README.md`, `background/README.md:66`, `:180-181`, `signoffs/README.md:11` | Descriptions |

Dashboard: no core dashboard JS/CSS/HTML names Fastmail (R `git grep` over `qorqut-code/dashboard` outside `tests/`).
Fastmail's own `fastmail.js` (208 lines) and `fastmail.css` (11 lines) depend on core globals `sgFrozenFields`,
`sgField`, `sgEmailTextHtml`, `registerSignoffRenderer`, `registerConversationReferenceReader` (R
`assets/fastmail.js:3-20` and last line; `dashboard/js/signoffs.js:318-324`; `dashboard/js/conversation.js:246-252`).

Tests: `qorqut-code/app/tests/test_fastmail_readable_body.py`; mentions in `test_extension_names.py:98-116`,
`test_tool_call_recovery.py`, `test_owner_inputs.py`, `test_on_demand_guidance.py`, `test_browser_worker_selection.py`;
dashboard `tests/fixtures/signoff-{focus-layout,chat-reference,browser-action}.html` load the real `fastmail.js`
(`:57`, `:41`, `:39`), `tests/signoff-chat-reference.test.js:11`, `tests/calendar-focus.test.js:437`;
`tools/ci/tests/test_changes.py:61`. The folder's README says `pytest tests` but the folder has no `tests/` (R
`README.md:66-72` of the folder; `git ls-files`). Engine tests: `services/email-engine/tests/` (3 files) and
`tools/outlook_watchdog/test_*`.

## 8. Packaging and delivery

**Bundle file path (downloads):**

| Step | Fact |
| --- | --- |
| Build | CI `release-checks.yml:96-104`: `pip wheel` of `extensions/qorqut-fastmail`, downloads `icalendar==7.3.0`, `python-dateutil==4.0.0`, `tzdata==2026.6`, then `extension_bundle.py --id fastmail … --output fastmail.tar.gz` (format 1: `EXTENSION.json` + `wheels/`, R `native_extension.py:46-64`). Kept 14 days as a CI artifact (R `release-checks.yml:130-138`). The Mac workflow builds no bundle (R `macos-checks.yml`, no bundle step). No workflow in the repo publishes it (R `.github/workflows/` holds `checks.yml`, `macos-checks.yml`, `release-checks.yml` only); whether a published release carries it was not checked |
| Install | `./qorqbot extension-install BUNDLE --sha256 HASH [--config FILE] [--resume]` (R `native_build.py:89-91`; `native_extension.py:387-394`). Refuses while Qorqbot runs (app lock, instance lock) (R `:248-262`), stops managed hosts and agent browsers, refuses while installation processes remain (R `:264-275`); checks checksum and wheels (R `:67-99`, `:298-310`); checks the core has the bundle's agentic sources (R `:311-317`); saves `--config` as `instance/config/extension-inputs/<sha256>.json` (dir 0700) (R `:318-345`); `pip install --no-index --no-deps --force-reinstall` into `runtime/venv` (R `:358-362`); then `python -m qorqut.bootstrap.extension_install --factory qorqut_fastmail.extension:create --config …` adds the selection entry, schema and agentic package under the instance lock (R `:366-372`; `qorqut/bootstrap/extension_install.py:1-7`). Journal `runtime/optional-install/<sha>/install.json` and `instance/config/extension-install.json`; an unfinished one blocks start (R `native_launch.py:924-926`). Prints "account setup remains explicit" (R `:375`) |
| The engine | Not in the bundle (R bundle wheels list above). Mac/Windows docs: "separate platform-neutral bundle" / "same separate Linux connector bundles" (R `docs/distribution/MACOS.md:55-57`, `WINDOWS.md:61-62`) |
| App update meeting it | `native_update.py:186-190`: if `config/extensions.json` holds any factory outside Google Calendar, treg, OpenRouter, WhatsApp, the update is refused ("Selected optional extensions need a compatible update bundle…"). The Mac app's update runs the same `./qorqbot update` (R `macos_app/electron/engine.js:346-358`). This is the refusal the contract names (R contract `:534`) |
| Removal | None for today's extensions (R contract `:533`) |

**Live (owner's server):** not a bundle. The redeploy script builds the wheel from source with `--with-fastmail` and
installs it into the release venv (R `~/qorqbot-redeploy/build/prepare.sh:133-139`; wheel in
`dev-555eb46/wheels/`). The engine is deployed separately by hand into `/opt/qorqut-email/runtime/<build>/` and a new
systemd drop-in per build (R section 5).

**Third-party packages:** Fastmail needs `httpx` (carried by the app, I: core uses `httpx`), `icalendar` 7.3.0 and
through it `python-dateutil`, `tzdata` (R `pyproject.toml:15`, `constraints.txt:3`; CI downloads them) — not pinned by
the app (R no pin found in `*.txt`/`*.toml`/`*.lock`). `pyproject.toml:15` also pins `qorqut-core==1.3.0.dev0`, the app's
current distribution version (R `qorqut-code/app/pyproject.toml:8-9`). The engine needs `httpx, pydantic, starlette,
uvicorn, cryptography` (R engine `pyproject.toml:13`) and, for Outlook, Node and `playwright-core` (R `package.json`,
`docs/CONFIGURATION.md:37-41`).

**Licence files:** both folders carry `LICENSE`, `LICENSES/Apache-2.0.txt`, `RELEASE-LICENSES.json`.

## 9. What does not fit the contract as it stands

**The contract forbids it:**

| Need | Contract says | Evidence |
| --- | --- | --- |
| Folder named `qorqut-fastmail` | Folder name equals the id | contract `:145`, `:505` |
| Package at the folder root | Code under `code/` | contract `:138-141`, `:566` |
| Configuration given to the factory from the installation's selection | Factory run with no argument; configuration in `config/extensions.json` for the same id refuses the folder | `extension_registry.py:316`; `:143-144` |
| A terminal helper that writes a CalDAV app password (`calendar_connect`) | Set-up is Qorqbot's tool and card; secret never outside the private part | contract `:370-371`, `:375-377`, `:121-122` |
| Token kept at `private/fastmail-admin-token`, CalDAV password in `config/calendar.json` | Keys go under `private/extensions/<id>/` through the private-file helpers | contract `:388` |

**The contract allows it but it is not built** (all refused by `CONTRACT_PARTS`, `extension_registry.py:179`, same on joined):

| Need | Contract / code | Evidence |
| --- | --- | --- |
| Signoff card renderer for the email (`assets`) | Rule 13 allows dashboard files for the approval card; loader refuses `assets` | contract `:411-412`; `extension_registry.py:179-180` |
| Card send stage (`signoff_outcomes`) | Not in the contract text; refused | `extension.py:74-75` |
| "No override can skip the send review" (`policy_rules`) | Rule 3 only says "held … by default" | contract `:367`; `extension.py:40-43` |
| Global capability `manage_fastmail` (`global_capabilities`), used by tools and the program | Contract gating is per-agent on/off plus `agents.allowed`; no capability part | contract `:57-59`; `operations.py:161-184` |
| Owner's chat mail reader (3 `owner_routes`, reader JS) | No route part for an extension | `extension.py:83-85` |
| Error HTTP statuses (`error_statuses`) | none | `extension.py:87-88` |
| `fastmail` calendar connection type (`calendar_providers`) | none | `extension.py:62-63` |
| Start-context guide (`operation_guidance`) | Replaced by a skill + skill-read gate (exists) | contract `:217-225`, `:542` |
| Global discovery of sends (`global_discovery_operations`) | none | `agents/resolver.py:96` |
| Paper reaching Fastmail's `route_client()` by id | "Which helpers … an extension may import" not decided; cross-extension call not described | contract `:647-648`; private `qorqut_paper/provider.py:12-29` |
| Durable background program (`runtime.programs.register` inside `install`) | Not listed; reachable through the install view (not tested) | `program.py:158-165`; `extension_registry.py:421-422` |
| New mail reaching agents as inbox events or attention items (`sources`, `owner_input_sources`) | Refused parts; contract offers `services` (built) and `timed` nudges (built) only | `extension_registry.py:179`; contract `:280-283`, `:539`, `:548` |
| The email engine as a process run and supervised by Qorqbot | `services` gives lifecycle steps inside Qorqbot; rule 14 packages wheels only; nothing for a separate long-running program with its own database, user and port | contract `:414-431`; `extensions.py:198-215` |
| Install from a bundle on a running installation, app update with it, removal | Built for contract extensions only; today's Fastmail bundle is format 1, `FACTORIES`-bound | contract `:533-534`; `native_extension.py:21`; `native_update.py:186-190` |
| Its tests in the folder | `tests/` beside `code/` | contract `:142`; folder has none |

**Mail arrival today** (for the plan): no push or poller reaches agents. The retired core mail model's inbox source
(`email_conversations`) stopped 2026-10-28 (R live counts, section 5). The Fastmail extension declares no service or
source (R `extension.py`); the engine does "no … agent waking" (R engine `README.md:99`). Agents read mail only by
calling `fastmail_messages_search`; on live 5 of 115 `reminders` rows mention Fastmail or inbox mail (R count only), so
reminders are the way it happens now (I). Under the contract a `services` loop can poll the engine (built) and a `timed`
nudge can tell an agent to look (built), but neither can create an inbox item, an attention-queue entry or route to a
worker (refused parts) (I from `extension_registry.py:179` and contract section 8).

**Where Fastmail and Paper's Outlook browser touch:** the same engine process hosts the Outlook web sender and
collector (R `engine_email/outlook_web.py`, `outlook_collection.py`; `EMAIL_OUTLOOK_WEB_FILE`); its unit files ship in
`services/email-engine/deploy/`; the one backup unit covers both (R `qorqut-email-backup.service`); Paper's sender
routes go through Fastmail's `route_client()` (R `client.py:164-190`). Fastmail's own tools never use Outlook (R
`operations.py`, no Outlook reference).

## 10. What an existing installation must carry over

| What | From (live) | To under the contract | Breaks if not carried |
| --- | --- | --- | --- |
| Engine address | `config/extensions.json` Fastmail entry `engine_url` | `private/extensions/fastmail/` (set-up value) | Every tool `operation_unavailable`/`provider_unavailable` (R `docs/OPERATIONS.md:85-86`) |
| Selection entry itself | `config/extensions.json` (factory `qorqut_fastmail.extension:create`) | Removed | Folder refused: "id … also selected" (R `extension_registry.py:143-144`); app update stays refused (R `native_update.py:186-190`) |
| Engine admin token | `private/fastmail-admin-token` (0600, 65 B) | `private/extensions/fastmail/` | Same as above |
| CalDAV connection | `config/calendar.json` (0600, one `fastmail` connection) | `private/extensions/fastmail/` if the calendar type moves into the extension; else stays core | `calendar_*` for that connection `provider_unavailable` (R folder `docs/CALENDAR.md:5-6`) |
| Which agents have it | `manage_fastmail` in 6 profiles (section 3) | Per-agent switches / `agents.on_after_setup` | Those agents lose the tools, or others gain them |
| Agentic package | `operations/agentic/plugins/imported-fastmail-metadata/` (+ `packages/…`) | `plugins/fastmail/` | Guide missing; old package left behind (I) |
| Program name for jobs | `fastmail.account_mutation`, 1149 rows, 0 open | Same name kept by the new code | Old jobs and receipts unreadable by `fastmail_receipt_get` (R `operations.py:290-315`); none open today |
| Signoff history and card stage | 417 `fastmail_*` Signoffs, 0 pending | Same operation names, outcome projection kept | Cards of past sends lose their stage (I: `outcome.py:5-6`) |
| Note references `fastmail:<account>:<id>` | 506 rows | Same prefix and owner reader | Chat/timeline links stop opening mail (I: `fastmail.js` reader, `owner_routes`) |
| Engine, its database, ledger, units | `/opt/qorqut-email`, `/var/lib/qorqut-email`, `/etc/qorqut-email`, `bazarlyk-email-engine.service` | Nothing moves unless the engine is brought under Qorqbot | Losing the send ledger allows double sends (R engine `README.md:83-87`) |
| Python wheel in the venv | `dev-555eb46/venv/…/qorqut_fastmail` | `extensions/fastmail/code/` in the app or a bundle | Old package importable beside new code (I; treg precedent R joined contract §15 builder note 3) |

---

## Questions for the owner

1. Is Fastmail built in (dormant in every download) or downloadable (bundle from the index)?
2. Is the email engine part of the Fastmail extension, a separate thing Qorqbot installs and supervises, or left as a separate service the owner runs himself as today?
3. Should a Mac or Windows installation be able to use Fastmail at all, given that no download carries the engine (options: Linux only, engine shipped for all three, engine run elsewhere and reached over Tailscale)?
4. Which roles may Fastmail be switched on for (`agents.allowed`: ordubashy, global-worker, learning-applier) and for which is it on after set-up (`agents.on_after_setup`)?
5. Should the six live agents that hold `manage_fastmail` keep it as an on-switch after the move, or start again from `agents.on_after_setup`?
6. Which values are typed at set-up (engine address, engine admin token, account id, CalDAV login and app password), and may Ordubashy hand them in?
7. Does the `fastmail` calendar connection move into the extension, stay in core's calendar configuration, or go?
8. Does the extension keep the id `fastmail`, and do the names `manage_fastmail`, `fastmail.account_mutation`, `imported-fastmail-metadata` and the `fastmail:` reference prefix stay as they are?
9. Should new mail reach agents by itself (a service plus a timed nudge, which the contract allows; or inbox items, which need a part not built), or stay with agents searching on reminders as now?
10. Is "no override can skip the send review" kept as a rule for Fastmail sends, which needs a part the contract does not take today?
11. Are the offline legacy-mail export and `qorqut_fastmail.legacy` kept in the extension, moved elsewhere, or deleted, given that live has no `email_*` tables?

## Not checked

- Engine database row counts, its env files and `zz-global-outreach.conf` (root-only); `/var/lib/qorqut-email*` contents.
- Whether any published GitHub release carries `fastmail.tar.gz` (no network).
- Whether `runtime.programs.register` and `runtime.application.fastmail = …` work for a contract extension at start (only read, not run).
- Whether a contract extension appears in `runtime.extensions` so Paper's `route_client` lookup would find it.
- Telegram Signoff posts for Fastmail sends; the 5 reminders' wording (counted only).
- `qorqut_fastmail/calendar.py`, `legacy.py`, `export.py`, `readable.py` in detail; engine `http.py`/`service.py` beyond routes.
- Whether `python-dateutil`/`tzdata` are present in the app's environment (only that no pin exists).
- Mac and Windows: nothing run; only docs and code read.
