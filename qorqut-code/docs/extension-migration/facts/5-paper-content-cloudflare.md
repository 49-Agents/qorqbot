# Facts 5: Paper, Content, Cloudflare helper (add-ons kept outside the public repository)

Sources: reference tree `~/qorqbot-public/worktrees/extension-migration-ref` (`dev` `a2da9f62`, called **ref**),
joined branch `~/qorqbot-public/worktrees/extensions-joined` (`5a05f3ab`, called **joined**), add-ons repository
`<add-on sources>` branch `project-only` `46f3096` (called **addons**), Paper service
`~/paper-service` (`7752a7e`), live instance `~/qorqbot-public/previews/pr11/full-instance` (called
**L**; the service sees it as `~/qorqut-v1.2` through `BindPaths=` in `/etc/systemd/system/qorqbot-pr11-full.service`),
live release `~/qorqbot-releases/dev-555eb46` (called **R**), redeploy scripts `~/qorqbot-redeploy/build/`.
Live database: `L/operations/.runtime/operations.sqlite3`, opened `mode=ro`; counts only. Tokens = characters / 4.

**How "paper", "content" and "cloudflare" hits were told apart.** Kept: hits on the package names (`qorqut_paper`,
`qorqut_content`, `qorqut_content_library`, `qorqut_cloudflare_compat`), their distribution names, the plugin id
`content-creation`, the source ids `"paper"`/`"content"`/`"content-library"` in agentic-layer tables, the table names
(`outreach_*`, `integration_*`, `content_session_*`), the routes (`/integrations/outreach`, `/content/sessions`) and the
release-exclusion patterns. Dropped: `paper` as a visual word in the notes editor (`dashboard/css/notes.css`,
`js/notes.js`, `js/lines-editor.js`, `js/focus-text.js` "paper" = text area), "paperclip" icon, "cold outreach" in role
text, `resource["content"]`/`text.py` "content" as a dict key, Cloudflare Turnstile in the browser captcha code
(`app/qorqut/browser/captcha.*`, `docs/BROWSER-CONTROL.md`).

---

# A. Paper

## 1. Identity

| Fact | Value | Mark |
| --- | --- | --- |
| Extension id | `paper` | read `addons/extensions/qorqut-paper/qorqut_paper/extension.py:32` |
| Distribution / package / version | `qorqut-paper` / `qorqut_paper` / `0.1.0`; needs `qorqut-core==1.3.0.dev0`, `httpx`, `PyJWT[crypto]` | read `qorqut-paper/pyproject.toml:6-14` |
| Folder | `addons/extensions/qorqut-paper/` (package directly in folder, no `code/`, no `extension.yaml`) | read (file list) |
| Factory | `qorqut_paper.extension:create` | read `L/config/extensions.json` (factory key, entry 2) |
| Separate program | Paper service `email-outreach` (`~/paper-service`, no remote; live runs release `~/.local/share/paper/releases/7752a7e…/venv/bin/email-outreach`, the repository's HEAD). A second copy of its source is in `addons/services/paper-service/` | read (`git rev-parse HEAD`, unit drop-ins) |
| Id passes the id rule | Yes (`^[a-z][a-z0-9_]{0,31}$`) | read `ref/qorqut-code/app/qorqut/extensions.py:44` |
| Package name rule `qorqut_<id>` | Fits (`qorqut_paper`) | read |
| Tool names rule `<id>_` | `paper_project_status/connect/retry` fit; `outreach_handoff_repair` does not | read `operations.py:18`, `extension.py:66` |
| Table names rule `<id>_` | None of its 10 tables fits: `integration_principals`, `integration_projects`, `outreach_*` (8) | read `qorqut_paper/schema.py:13-132` |
| Workspace type key | `campaign_review` (not `<id>_…`) | read `workspace.py:15` |
| Wire names | Paper service calls a project "business". All such names (`business_id`, `business_ids`, `business_name`, `/api/v1/integrations/qorqut/business-registrations`, `…/business-routes`, purposes `business_registration`/`business_route`, context kinds `business`, resource prefix `business/`) are only in `qorqut_paper/paper_names.py:14-97` | read |

## 2. Code part: what it declares

Contract loader on **ref** and **joined** accepts only `catalog`, `install`, `services`, `setup_handler`, `tables`
(`extension_registry.py:179`, identical on joined); any other overridden part is refused with "Its code uses …, which this
version of Qorqbot does not take from an extension yet" (`:180`, `_unused_parts` `:268-272`); `storage()` is refused with
"Its code declares storage(); … tables()" (`:159`). Paper today is loaded only through the old selection path
(`extensions.py:690-704`), never through the contract loader.

| Part (Paper uses it) | What | Contract loader |
| --- | --- | --- |
| `storage()` | 10 tables, 8 indexes, 1 trigger; `required_tables` projects, principals, tasks, inbox_changes (`schema.py:135-152`) | refused (`:159`) |
| `catalog()` | `outreach_handoff_repair` (owner only, dashboard+worker), `paper_project_status` (read), `paper_project_connect`, `paper_project_retry` (`extension.py:64-68`) | accepted |
| `history()` | 10 table classifications (`extension.py:40-46`) | refused (`:180`) |
| `workspace_types()` | `campaign_review` "Outreach" for ordubashy, global-worker (`workspace.py:20,63`) | refused |
| `item_kinds()` / `sources()` | inbox source `outreach_events`, item kind `outreach`, subscribable (`inbox.py:17-18,56-58,94`) | refused |
| `native_connections()` | MCP server `outreach-paper` attached to roles ordubashy, global-worker, with orientation and guidance texts (`native.py:18-24`, `extension.py:85-87`) | refused; also contract rule 2 forbids a tool server of its own (`EXTENSION-CONTRACT.md:365-366`) |
| `note_derivations()` | handoff note names the email message (`extension.py:89-97`) | refused |
| `assets()` | `campaign-review.js` (23 434 B), `campaign-review.css` (1 726 B) served at `/extensions/paper/assets/` (`extension.py:34-35,99-100`) | refused |
| `integration_adapter()` | bearer credential of the Paper service resolved against `integration_principals` (`extension.py:139-146`) | refused |
| `owner_routes()` | `POST /api/root/integrations/outreach/assertion`, `POST /api/root/integrations/outreach` (`web.py:113-115`) | refused |
| `integration_routes()` | `events`, `sends`, `handoffs`, `context` for slug `outreach` (`web.py:118-120`) | refused |
| `web()` | reverse proxy of prefix `/integrations/outreach/ui` to the Paper service, plus one frame rule (`web.py:122-128`, `host.py:12`) | refused |
| `install()` | registers HandoffRepair and ProjectControls; with `host` builds AssertionService and OutreachRegistrations (`extension.py:115-129`) | accepted |
| `services()` | `outreach_registrations` worker thread, `start_before="changes"`, `stop_before="previews"` (`extension.py:131-136`) | accepted |
| Agent preparation files | helper script `.qorqut/integrations/outreach-paper/mcp` written into each prepared agent workspace (`native.py:58-75`); guidance appended to `CLAUDE.md`/`AGENTS.md` (`ref/.../bootstrap/preparation.py:600-604`) | not a contract part |
| Optional dependency | sender routes need the `fastmail` extension selected (`provider.py:12-24`) | contract has `requires.extensions` |

## 3. Tools

| Tool | Held for approval | Who may call | Mark |
| --- | --- | --- | --- |
| `paper_project_status` | no (`supports_signoff=False`) | configured Ordubashy or owner (`operations.py:27-51`) | read |
| `paper_project_connect`, `paper_project_retry` | no | same | read |
| `outreach_handoff_repair` | no; owner only, not an agent tool | dashboard, worker | read `extension.py:66` |
| Paper service tools over `outreach-paper` | per the Paper service's own policy | every agent with a token file | read `paper-service/src/email_outreach/mcp/server.py:87-117`: lists the operations of its registry the caller may use; registry holds 196 operation names (counted `.operation("…")`) |

Live: helper script and token file exist for Ordubashy and the nine active global workers (atlas, cedar, compass, folio,
harbor, lens, meter, scout, sentinel); not for learning-applier (read: file presence check; token folder holds 10
`.token`, 21 `.paper-scope.json`). `outreach_agent_credentials`: 10 `pending`, 1 `revoked` (read). Mechanism: role list
`native.py:21` plus a token file, no selection switch. Live calls recorded: `paper_project_connect` 2 (last 2026-11-19),
`outreach_handoff_repair` 1 (idempotency_receipts, read).

## 4. Set-up today

| Item | Where | Mark |
| --- | --- | --- |
| Selection and config | `L/config/extensions.json` (mode 600) entry `qorqut_paper.extension:create`, keys `command`, `token_root`, `host.{base_url,audience,subject,private_key_file,dashboard_origin}` | read (key names only) |
| Paper service address | `http://127.0.0.1:8840` (`host.base_url`; also env `QORQUT_OUTREACH_BASE_URL` in `L/config/dashboard-1096.env`) | read |
| Qorqbot → Paper | Ed25519-signed assertions; private key file `~/qorqut-v1.2/config/private-files/files/.config/bazarlyk/qorqut/outreach-assertions.key` (= `L/config/private-files/…`, 119 B, mode 600); Paper verifies with `~/.config/bazarlyk/email-outreach/qorqut-assertions.pub` | read (`ls`, config key names) |
| Paper → Qorqbot | integration bearer secret in `~/.config/bazarlyk/email-outreach/qorqut.token` (65 B, 600); Qorqbot keeps it hashed in `integration_principals` (1 row) | read `outreach.py:1-5`, `ls` |
| Agents → Paper | per-agent `<agent id>.token` in `token_root` = `~/.config/bazarlyk/email-outreach/agents` (dir 700, files 600), written by the bridge's credential worker (`agent_credentials.py:84-92,367`) | read |
| Paper → mail | Paper config `transport_kind=engine_email`, engine at `http://<private address>:8835`, secret file `~/.config/bazarlyk/email-outreach/engine-email.token`; transport `outlook_web` drives the Outlook browser (`paper-service/src/email_outreach/domain/methods.py:131-133`) | read (config key names, scheme) |
| Who did it | by hand: config file edits, key files placed by hand, systemd units; no card, no Ordubashy tool, no onboarding step | inferred (no code path writes these files except token files) |
| Contract kind | none fits as is: the owner types nothing; a key pair and an integration secret are exchanged between two programs. Nearest: `none` (built) with set-up done by the extension's code, or `key` (built, `extension_setup.py`) | inferred |

## 5. Data and processes

Tables (core database, defined in the extension's `storage()`; none starts with `paper_`), live row counts:
`integration_principals` 1, `integration_projects` 18, `outreach_events` 54, `outreach_handoffs` 318, `outreach_sends` 1 775,
`outreach_assertions` 50 330, `outreach_agent_credentials` 11, `outreach_project_registrations` 17, `outreach_project_routes`
17, `outreach_route_settings` 1 (read). Foreign keys to core `projects`, `principals`, `tasks` (`schema.py:17-128`);
trigger `inbox_capture_outreach_events_insert` inserts into core `inbox_changes` and calls `inbox_actor()`
(`schema.py:55-59`). Each of the 318 handoffs created one Task through `tasks_create` (`outreach.py:382`; 318 distinct
`task_id`, all in `tasks`, 7 projects; read). `inbox_changes`/`inbox_subscriptions` rows for `outreach_events`: 0.

Files on the installation:

| Path | Size / mode | Written by | Mark |
| --- | --- | --- | --- |
| `L/extensions/paper/` (dir 755) holding `agents/` (dir 700, empty, 2026-10-28) | – | default token root `<instance>/extensions/paper/agents` when `token_root` is unset (`native.py:36-38`), created by `agent_credentials.py:367` | read; who created it on 10-28 inferred (live config now names another root) |
| `L/operations/.runtime/outreach-agent-credential-locks/` (dir 700, 21 empty `.lock` files 600) | – | `agent_credentials.py:192-203` (beside the database) | read |
| `L/config/private-files/files/.config/bazarlyk/qorqut/outreach-assertions.key` | 119 B, 600 | by hand | read |
| `L/state/paper-followups-deploy-20261028T233104Z/outreach.sqlite3` (+wal, shm) | – | a deploy copy | read (`find`); purpose not checked |
| Outside the instance: `~/.config/bazarlyk/email-outreach/` (config.toml 600, env, tokens, `agents/`), Paper database `~/.local/share/bazarlyk/email-outreach/outreach.sqlite3` (≈603 MB, mode **644**; 99 tables; contacts 2 086, campaigns 88, businesses 18, enrollments 1 793, suppressions 100, credentials 38) | | Paper service | read |

Processes (Linux only; nothing for Mac or Windows):

| Process | Unit | Mark |
| --- | --- | --- |
| Paper API | user unit `~/.config/systemd/user/email-outreach-api.service` + drop-ins `99-qorqut-v13.conf`, `zz-independent.conf`: `email-outreach serve-http --host 127.0.0.1 --port 8840` | read |
| Paper worker | user unit `email-outreach-worker.service`, same drop-ins: `email-outreach worker` | read |
| Outlook browser | system unit `/etc/systemd/system/qorqut-outlook-browser.service` (User <login user>, `LoadCredential=keyring-password:/etc/qorqut-email/…`, `desktop_session.py run /etc/qorqut-browser-desktops/outlook.json`), drop-in `99-migration-hold.conf`; watchdog `qorqut-outlook-watchdog.timer` (30 s, root) | read |
| Email engine | system unit `bazarlyk-email-engine.service` (another area) | read |
| Bridge worker | thread `outreach_registrations` inside Qorqbot | read `extension.py:131-136` |

## 6. Agent text

| Text | Tokens | Who gets it, how | Mark |
| --- | --- | --- | --- |
| `qorqut_paper/agentic-assets/prepared.md` | 171 | start text of an agent with a token file | read `native.py:78-83`, `ref/.../bootstrap/preparation.py:524` |
| `unprepared-owner.md` | 127 | Ordubashy without a token file | read |
| `unprepared-worker.md` | 41 | other served roles without a token file | read |
| `guidance.md` | 117 | appended to `CLAUDE.md` and `AGENTS.md` of prepared agents | read `preparation.py:600-604` |
| `index.json` | 207 | index of the four, read by `ref/.../agentic/text.py:24` | read |
| Agentic-layer copy | package `imported-paper-metadata` under `L/operations/agentic/plugins/` (5 instruction entries incl. `extracted/qorqut_paper/outreach.py/REPAIR_NOTE_PREFIX.txt`, plus 4 docs) | built by `ref/.../agentic/inventory.py:773-790` | read |

No skill, no hooks or nudges, no `hooks.yaml`. The only notes are those start texts and the handoff note prefix.

## 7. Core entanglement (ref)

| path:line | What it does |
| --- | --- |
| `qorqut-code/app/qorqut/agentic/installation.py:32,39` | source `paper` → `qorqut-paper`; optional set `paper` with package `imported-paper-metadata` |
| `qorqut-code/app/qorqut/agentic/inventory.py:16,773-790,852,874` | source id `paper`; reads `qorqut_paper/native.py`, `extension.py`, `outreach.py`, `agentic-assets/index.json` into the agentic layer |
| `qorqut-code/app/qorqut/agentic/text.py:24,93` | index path `qorqut_paper/agentic-assets/index.json`; finds the package root of `qorqut_paper` |
| `qorqut-code/app/qorqut/agentic/upgrade.py:253` | `paper` in `SELECTION_IDS` |
| `qorqut-code/app/qorqut/domains/tasks/relocation.py:8,66-69` | `TASK_RECEIPTS = ("outreach_handoffs",)` moves Paper's receipts with a Task |
| `qorqut-code/dashboard/js/task-move.js:9` | label "Outreach handoff receipts" |
| `qorqut-code/dashboard/js/agentpane.js:110-116` | `campaign_review` pane view retired: Paper's assets load (`:49-70`) but the view is never shown (inferred from the two) |
| `qorqut-code/app/qorqut/release_worker/manifest.py:25,32,247`, `release_worker/adapters.py:821` | release category `outreach` (independent engine) |
| `qorqut-code/app/tools/check_installed_host.py:48` | wheels `paper-service`, `qorqut-paper` for selection `paper` |
| `qorqut-code/app/tools/rehearse_agentic_install.py:75` | rehearsal selects `qorqut_paper` |
| `qorqut-code/tools/prepare-local.py:14,105,112,407` | local preparation installs the Paper bridge and service |
| `qorqut-code/tools/distribution/runtime_source.py:44,49,117` | download excludes `paper` family and import root `qorqut_paper`, `email_outreach` |
| `qorqut-code/qorqut-operations/tools/check_installed_wheel.py:62` | asserts `qorqut_paper` not imported |
| `qorqut-code/app/qorqut/extensions.py:5,15,56` | docstrings name Paper |

Tests: `addons/extensions/qorqut-paper/tests/` (11 files, Python and JS); core `app/tests/test_task_move_history.py` names
`outreach_handoffs`. None run.

## 8. Packaging and delivery

| Fact | Mark |
| --- | --- |
| Live code: wheel `R/wheels/qorqut_paper-0.1.0-py3-none-any.whl` (2026-11-23 19:49, 664) installed in `R/venv`; folder copy in `R/instruction-export/extensions/qorqut-paper` | read |
| The installed files equal `addons/extensions/qorqut-paper` (26 files equal) and the instruction-export folder | read (`addons-wheels.py compare`, read-only) |
| At a redeploy `prepare.sh` copies every wheel of the live release (`build/prepare.sh:153-157`), pins from the live `requirements.txt` (`R/build/requirements.txt:50`), and copies the three add-on folders into `instruction-export/extensions/` (`:170`) and their records into `SOURCE-MANIFEST.json` (`:171-178`). `--addons-from` / `--addon-wheels-from-source` (`:12-21,142-151`) and `export-addons.py` take them from an add-ons commit instead. `dev-555eb46` was built with the default (carried over from `dev-750e1cd`, `R/build/built-with.json`) | read |
| The agentic upgrade refuses an export without the installed optional sources (`ref/.../agentic/upgrade.py:308-329`), which is why the folders must be in the export | read |
| No download carries it (Linux, Mac, Windows): `runtime_source.py:40-50,114-118` | read |
| Third-party: `httpx`, `PyJWT[crypto]` (both in the app's wheel set: `R/wheels/httpx-0.28.1`, `pyjwt-2.13.0`, `cryptography-50.0.0`) | read |
| Licence file: none in the folder | read (`find -iname LICEN*`) |

## 9. What does not fit the contract

| Need | Contract / code | Kind |
| --- | --- | --- |
| Tables named `outreach_*`, `integration_*` | rule 11 names `<id>_` (`EXTENSION-CONTRACT.md:389-393`); `NOT_NAMED` (`extension_registry.py:166`) | forbids |
| Foreign keys to `projects`, `principals`, `tasks`; trigger writing `inbox_changes`, calling `inbox_actor()` | rule 11: may reach only own tables (`EXTENSION-CONTRACT.md:390-393`; `composition/extension_tables.py:6-10,163,185-198`) | forbids |
| `storage()` | refused (`extension_registry.py:159`) | forbids |
| Own tool server `outreach-paper` on agents | rule 2 (`EXTENSION-CONTRACT.md:365-366`) | forbids |
| Tool `outreach_handoff_repair` | rule 1 `<id>_` (`:363-364`) | forbids |
| Inbox source, item kind, workspace type, note derivation, history classes, integration adapter, owner and integration routes, reverse proxy with frame rule, assets | `CONTRACT_PARTS` (`extension_registry.py:179`) | allows-not-built (contract text has no place for routes, proxy, inbox sources or workspace types; assets only for what the card cannot show, rule 13) |
| Embedded Paper web app at `/integrations/outreach/ui` | rule 13: no screen of its own beyond what the card cannot show (`EXTENSION-CONTRACT.md:411-412`) | forbids as written |
| Keys outside `private/extensions/paper/` (config private-files, `~/.config/bazarlyk/…`) | rule 10 (`:388`) | forbids |
| Separate service under systemd, Outlook browser unit | contract has no installer for outside programs; `code/` may hold "the source of a helper program" (`:147-148`) | allows-not-built |
| Start texts in agents' `CLAUDE.md`/`AGENTS.md` | contract: text only through skills and `hooks.yaml` (`:228-229`) | forbids |
| Requires `fastmail` extension | `requires.extensions` (`:195`) | built |

## 10. What an existing installation must carry over

| What | From | To under the contract | Breaks if not carried |
| --- | --- | --- | --- |
| 10 tables with their rows (318 handoffs tied to Tasks, 1 775 sends, credential states) | `operations.sqlite3` | `paper_*` tables (rename not built; update may not change tables, rule 11) | handoff receipts, allowlist, registration and route state; Task relocation (`relocation.py:69`) |
| Assertion private key | `L/config/private-files/files/.config/bazarlyk/qorqut/outreach-assertions.key` | `private/extensions/paper/` | Qorqbot can no longer sign to Paper |
| Integration secret (hash in `integration_principals`; plain copy in Paper's config) | database + `~/.config/bazarlyk/email-outreach/qorqut.token` | private part + table | Paper's calls to Qorqbot refused |
| 10 agent token files and 21 scope files | `~/.config/bazarlyk/email-outreach/agents/` | `private/extensions/paper/agents/` (inferred) | agents lose Paper tools |
| Config block (`host`, `command`, `token_root`) | `L/config/extensions.json` | manifest/set-up | bridge inert |
| Empty `L/extensions/paper/agents/` | instance | an install of a contract `paper` moves the whole `L/extensions/paper/` to `L/extension-backups/<change>/paper` (`extension_change.py:262,333-335`); a removal accepts any folder there (`:279`); while `qorqut_paper` is still selected, a contract folder `paper` is refused (`extension_registry.py:150-151`); `discover` ignores a folder with no `extension.yaml` (`:135`) | nothing in use today (live `token_root` points elsewhere; inferred) |
| Lock folder | `L/operations/.runtime/outreach-agent-credential-locks/` | private part | none (recreated) |

---

# B. Content (library, extension, channels)

## 1. Identity

| Part | Id / names | Version | Mark |
| --- | --- | --- | --- |
| Extension | id `content`; `qorqut-content` / `qorqut_content`; factory `qorqut_content.extension:create` | 0.1.0 | read `qorqut_content/extension.py:201`, `pyproject.toml:6-7` |
| Library | wheel `qorqut-content-library` / `qorqut_content_library` (under `src/`), stdlib only | 0.7.0 | read `content-library/pyproject.toml:6-14` |
| Library's plugin | `content-creation` (agentic package format: `plugin.yaml`, `tools.yaml`, `rules.yaml`) | 0.8.0 | read `content-library/plugin.yaml:2-3` |
| Channel packages | `channels/<id>/` plugin-only packages: hackernews-posts 0.2.0, landing-page-creation 0.4.0, motion-graphics-animations 0.2.0, readme-creation 0.2.0, reddit-organic-creation 0.3.0, reddit-organic-founders-builders 0.2.0, reddit-paid-ads 1.5.0, x-posts 0.2.0; `tools: {}` each | read `channels/*/plugin.yaml` |
| Id rule | `content` passes; package `qorqut_content` fits; library package `qorqut_content_library` would read as id `content_library` = `content` + `_library`, refused by the id rule if `content` is published (`EXTENSION-CONTRACT.md:496-498`) | read / inferred |
| Tool names | all 14 start with `content_` | read `wire.py:82-122` |
| Tables | `content_session_invocations`, index `content_invocations_recovery`, trigger `content_invocations_identity_immutable`: fit `content_` | read live `sqlite_master` |
| Channel ids | hyphenated (`x-posts`); the extension id rule has no hyphen; as skill ids under the contract they would need the `content-` prefix (`EXTENSION-CONTRACT.md:219-220`) | read / inferred |

## 2. Code part: what it declares (extension `qorqut_content`)

| Part | What | Contract loader |
| --- | --- | --- |
| `storage()` | one table, index, trigger; FKs to `principals`, `projects` (`schema.py:16-17,38`) | refused (`extension_registry.py:159`) |
| `catalog()` | 14 entries (`extension.py:210-214`) | accepted |
| `history()` | `content_session_invocations` technical (`:244-246`) | refused |
| `package_validators()` | validators for `content-creation`, `reddit-organic-creation` and 7 procedure-only channels (`:204-206`, `creation.py:12-17`); `reddit-paid-ads` not among them | refused |
| `sources()` | inbox source `content_sessions` with pointer `content_session` (`:251-252`) | refused |
| `error_statuses()`, `operation_guards()` | owner boundary for owner operations (`:217-227,260-264`) | refused |
| `agent_routes()` | `/agent/content/files` (`:266-271`) | refused |
| `web()` | owner canvas route `/content/sessions/{session_id}/{content_path:path}` GET/HEAD/POST (`:273-281`) | refused |
| `install()` | builds `ContentSessions` and registers the 14 operations (`:284-286`, `service.py:60-76`) | accepted |
| `services()` | `content_sessions`, `start_before="telegram"`, `stop_before="context"` (`:288-293`); workers: two local-copy threads, one backup thread, one inbox dispatcher (`workers.py:1`) | accepted |
| Library | no `Extension`; modules, gallery page `index.html`, `sessions-ui.js`, `drafts.js`, `entrypoints/*.py`; standalone `server.py` | not an extension |

## 3. Tools

| Tools | Held for approval | Exposure | Mark |
| --- | --- | --- | --- |
| Agent tools (8): `content_session_start`, `content_sessions_list`, `content_session_get`, `content_session_inputs_add`, `content_session_message_add`, `content_session_round_submit`, `content_experiences_list`, `content_experience_get` | no (`supports_signoff=False`) | mcp + dashboard; `plugin_requirement='content-creation'` | read `service.py:61-75`, `creation.py:6-10` |
| Owner operations (6): `content_session_abandon`, `_complete`, `_draft_set`, `_file_add`, `_review`, `_round_feedback` | no | dashboard, owner only | read |

Who has them: only an agent with the `content-creation` plugin pinned. Live pins (`agent_profiles.profile_json`, read):
**atlas** (global-worker) has `content-creation` and six channel pins (hackernews-posts, landing-page-creation,
motion-graphics-animations, readme-creation, reddit-organic-creation, x-posts). No other agent. With `enabled:false`
every call answers `content_sessions_unavailable` (`service.py:78-80,207,299,621`; inferred that the 8 tools are still
listed to Atlas). Live calls: 39 invocations, last 2026-11-14 (read).

## 4. Set-up today

| Item | Fact | Mark |
| --- | --- | --- |
| On/off | `L/config/extensions.json` entry 0 config is exactly `{"schema_version":1,"enabled":false}` since 2026-11-25; the only accepted off form (`config.py:28`) | read |
| Before | `~/qorqbot-perf-2026-11-23/content-off/extensions.json.before` (600): `enabled:true`, `managed_root`, 10 `project_file_roots`, 8 `channels` each with `package{id,version,digest}`, `binding{binding_path,contract,dataset_id,dataset_path,plan_digest,receipt}`, `instructions` | read (key names) |
| Stale copy | `L/config/installation.json` key `extensions` (7 entries, Content `enabled: true`, no OpenRouter) and key `content_sessions` (`enabled: true`). The service reads `--extensions-config L/config/extensions.json` (unit `ExecStart`); `installed_selection()` without that option reads `installation.json` (`ref/.../extensions.py:707-712`, `service/main.py:260`, `migration/package_adoption.py:152`, `service/runtime.py:438`) | read |
| Secrets | none; channel bindings point at dataset files | read |
| Contract kind | `none` (built) | inferred |

## 5. Data and processes

| Item | Fact | Mark |
| --- | --- | --- |
| Table | `content_session_invocations` 39 rows (core DB, defined by the extension) | read |
| Recorded sessions | `~/content-creation/recorded-sessions/` (700, 37 MB): `.invocations/`, `projects/<project uuid>/sessions/<session uuid>/`; 6 sessions in 2 projects | read |
| Channel experience datasets | `~/content-creation/datasets-v3/plugin-experiences/<channel>/` (8 folders) | read |
| Project content folders | `L/operations/projects/<slug>/content/{inputs,assets}` (e.g. 49IDE `content` 1.3 GB) | read (`du`) |
| Standalone gallery still running | transient user unit `qorqbot-ph-launch-20261025.service` since 2026-10-25: `gallery/server.py` from `L/operations/projects/49IDE/content/qorqbot-ph-launch-20261025` on <private address>:8963 (the library's old standalone mode, `templates/content-gallery/`) | read |
| Off means | factory runs; table joins the composition and its fingerprint (`ref/.../composition/assembly.py:107`); 14 operations registered; package validators, inbox source, error statuses, guard, agent route and canvas route registered; service step declared but `start()` returns at once, so no threads (`service.py:92-93`) and `event_visible` is False (`:840-841`) | read |
| Platforms | Linux only in practice; motion-graphics channel needs Node packages `ffmpeg-static 5.3.0`, `ffprobe-static 3.1.0`, `gsap 3.15.0`, `playwright 1.63.0` (`channels/motion-graphics-animations/package.json`) | read |

## 6. Agent text

Two delivery paths reach agents today.

| Path | What | Tokens | Who | Mark |
| --- | --- | --- | --- | --- |
| Agentic layer package `imported-content` (`L/operations/agentic/plugins/imported-content/native/`) | skills content-creation 2 869, content-foundations 1 633, content-gallery 3 041 (+4 references 3 294), content-demand-thinking 391, pull-framework 2 015 (+3 references 7 475), pull-framework-content 736; built from `addons/extensions/qorqut-content/skills/` by `inventory.py:749-761` | ≈21 450 | agents with the `content-creation` pin (Atlas) | read |
| `imported-content-templates` | creative-channel template and provenance snapshot | – | template, not enabled | read |
| `imported-custom-<channel>` | 6 of the 8 channels on live (no reddit-organic-founders-builders, no reddit-paid-ads); one `SKILL.md` each; repo sizes (all `.md`): x-posts 707, hackernews 730, readme 761, landing-page 3 623, founders-builders 4 682, motion 7 624, reddit-paid-ads 16 133, reddit-organic 16 815 | see sizes | pinned agents (Atlas) | read |
| User-level Claude skills | `~/qorqbot-public/previews/pr11/full-native/claude/skills/` (the live service's `CLAUDE_CONFIG_DIR`) and `~/.claude/skills/` hold six symlinks `bazarlyk-plugin-content-{demand-thinking,foundations,gallery}` → `~/bazarlyk/content-creation/skills/…` (commit `2a20344`, 2026-10-04) and `bazarlyk-plugin-pull-framework{,-content,-founder}` → `~/bazarlyk/right-framework-of-thinking/pull-framework/…` (`1675a74`); 414 + 1 498 + 3 177 + 2 004 + 772 + 457 tokens of `SKILL.md`; the three content ones differ from the add-ons copy | ≈8 300 | every Claude-run live agent, independent of the Content switch (inferred from `CLAUDE_CONFIG_DIR`); this session sees them too | read |

No hooks or nudges; no tool-result notes.

## 7. Core entanglement (ref)

| path:line | What it does |
| --- | --- |
| `qorqut-code/app/qorqut/agentic/installation.py:32,37-38` | sources `content`, `content-library`; optional set with package `imported-content`, bindings `extension content`, `plugin content-creation` |
| `qorqut-code/app/qorqut/agentic/inventory.py:16,18,220,749-772,837,874,897` | `CONTENT_SKILLS` list; builds `imported-content` from the add-on folder; requires `content-library` source |
| `qorqut-code/app/qorqut/agentic/managed_witness.py:322` | owner of `content-library` is `content` |
| `qorqut-code/app/qorqut/agentic/upgrade.py:253` | `content` in `SELECTION_IDS` |
| `qorqut-code/app/tools/check_installed_host.py:48` | wheels `content-library`, `qorqut-content` |
| `qorqut-code/app/tools/rehearse_agentic_install.py:74` | selects Content disabled |
| `qorqut-code/tools/prepare-local.py:14,106,115,407,482` | `--with-content` installs both wheels |
| `qorqut-code/tools/distribution/runtime_source.py:45,49-50,118` | excluded family `content`, import roots `qorqut_content`, `content_library` |
| `qorqut-code/qorqut-operations/tools/check_installed_wheel.py:62` | asserts `qorqut_content` not imported |
| `qorqut-code/docs/plugin-authoring/README.md`, `docs/v1.3/*`, `docs/INSTALLATION.md`, `docs/REPOSITORIES.md` | docs name content (not opened line by line) |

No dashboard JavaScript names Content; the canvas page is the library's own `index.html` and `sessions-ui.js`. Tests:
`addons/extensions/qorqut-content/tests/` (9 files); `services/paper-service/plugins/email-creation/tests/test_gallery_integration.py`.

## 8. Packaging and delivery

| Fact | Mark |
| --- | --- |
| Live wheels `qorqut_content-0.1.0` (44 386 B) and `qorqut_content_library-0.7.0` (119 019 B), 2026-11-23, carried over; equal to the add-ons folders (12 and 26 files) | read |
| Skills reach the agentic layer from `R/instruction-export/extensions/{qorqut-content,content-library}` at an agentic upgrade, not from the wheel (the `qorqut-content` wheel has no package data, `pyproject.toml:22-24`) | read / inferred |
| Channel packages: not in the redeploy; they live in the instance's agentic layer; their committed source is `addons/channels/` (converted copy, commit `46f3096`) | read |
| Gallery: a page served by the app at `/content/sessions/<id>/…` (route `extension.py:280`), drawn by the library's own page and script; a standalone gallery server per piece in the older mode | read |
| No download carries it (`runtime_source.py:45`) | read |
| Third-party: `jsonschema` (in app wheels); Node packages for motion graphics | read |
| Licence: `PROVENANCE.md:124-128`: the PULL source had no licence file, none carried | read |

## 9. What does not fit the contract

| Need | Contract / code | Kind |
| --- | --- | --- |
| The gallery: a page of its own on a route of the app (`/content/sessions/{id}/{path}`, GET/HEAD/POST) | rule 13 allows dashboard files only for what the Connections card cannot show, example "how its approval card looks" (`EXTENSION-CONTRACT.md:411-412`); the gallery is a full review screen outside the dashboard; `web` is refused by the loader (`extension_registry.py:179`) | forbids as written |
| Agent file route `/agent/content/files` | `CONTRACT_PARTS` | allows-not-built (no place in the contract text) |
| `storage()` with FKs to `principals`, `projects` | rule 11, `:159` | forbids |
| Inbox source, package validators, guards, error statuses, history | `CONTRACT_PARTS` | allows-not-built |
| Channel packages as separate agentic packages pinned per agent with their own `plugin.yaml` | contract: one plugin part per extension at `plugins/<id>/`, skills ids `<id>` or `<id>-…` (`:213-220`) | forbids as separate packages; fits as skills of one extension (inferred) |
| Tools gated by a plugin pin (`plugin_requirement`) | contract: tools follow the extension's on/off per agent (`:57-59`, rule 4) | different mechanism, built for contract extensions |
| Recorded data outside the instance (`~/content-creation`) | rule 10 (`:388`) | forbids |
| Library as a second wheel pinned `==0.7.0` | rule 14: wheels in the bundle, pinned in `code/constraints.txt` (`:416-417`) | built |
| Node and Playwright for motion graphics | contract carries Python wheels only | allows-not-built |
| Off by config value, not by per-agent switch | contract on/off per agent, `ready` status | built for contract extensions |

## 10. What an existing installation must carry over

| What | From | To | Breaks if not carried |
| --- | --- | --- | --- |
| `content_session_invocations` (39 rows) | core DB | stays (name fits `content_`); declared through `tables()` | replay and recovery of recorded calls |
| 6 open recorded sessions, invocations journal | `~/content-creation/recorded-sessions/` | `private/extensions/content/` (or kept path) | sessions unreadable |
| Channel datasets and bindings | `~/content-creation/datasets-v3/`, the `channels` block of the before-file | private part / plugin | channel experiences gone |
| Plugin pins of Atlas | `agent_profiles` | per-agent switch of `content` | Atlas loses skills and tools |
| Agentic packages `imported-content`, `imported-content-templates`, 6 `imported-custom-*` | `L/operations/agentic/plugins/` | `plugins/content/` | skills gone; the agentic upgrade today refuses dropping an installed optional source (`upgrade.py:308-329`) |
| Selection entry and composition fingerprint | `L/config/extensions.json`, stale `installation.json` | registry | a store prepared for another selection is refused (`assembly.py:107`) |
| Six user-level `bazarlyk-plugin-*` symlinks | live `CLAUDE_CONFIG_DIR/skills` | none in the contract | not part of the extension today |

---

# C. Cloudflare helper

## 1. Identity

| Fact | Value | Mark |
| --- | --- | --- |
| Id | `cloudflare_compat` (passes id rule) | read `qorqut_cloudflare_compat/extension.py:9` |
| Distribution / package / version | `qorqut-cloudflare-compat` / `qorqut_cloudflare_compat` / 0.1.0; needs `qorqut-core==1.3.0.dev0`, `httpx` | read `pyproject.toml` |
| What it is | a small compatibility package: an `Extension` with `catalog()` and `install()` only, carrying three operations moved out of core ("continuity for the existing Cloudflare provisioning tools", `extension.py:1`); no folder of agent text, no tables | read |
| Origin | `SOURCE-RECEIPT.json`: from wheel `previews/pr11/full-migration/compat-wheels/qorqut_cloudflare_compat-0.1.0-py3-none-any.whl`, change "Rename host import and requirement to qorqut only" | read |
| Tool names rule | `cloudflare_*` do not start with `cloudflare_compat_` | read |
| Package rule | fits `qorqut_cloudflare_compat` | read |

## 2. Code part

| Part | Contract loader |
| --- | --- |
| `catalog()`: 3 entries, `compound`, no Signoff (`extension.py:10,13-14`) | accepted |
| `install()`: `register_cloudflare(runtime, runtime.workspace)` imports core `qorqut.service.environment_write`, `qorqut.service.local`, `qorqut.agents.global_scope`, `qorqut.management.identity` (`operations.py:15-21,454-466`) | accepted; which core helpers an extension may import is undecided (`EXTENSION-CONTRACT.md:648`) |
| `create(config)` refuses any config (`extension.py:17-20`) | – |

## 3. Tools

| Tool | Held for approval | Who | Mark |
| --- | --- | --- | --- |
| `cloudflare_zone_token_ensure` | no | owner or configured Ordubashy, project selected and active | read `operations.py:178-187,212-223` |
| `cloudflare_dns_records_ensure` | no | same | read `:188-199` |
| `cloudflare_api_request` (any Cloudflare API v4 call with the installation's full-access token, "Changes apply immediately") | no | same | read `:200-210` |

**Ordubashy's calls fail on live.** `access()` calls `configured_ordubashy(uow, require_codex=False)` (`operations.py:220`);
core's function takes only `uow` since commit `a61b0adf` "Allow either native CLI for Ordubashy" (2026-11-03, on `dev`;
`ref/.../management/identity.py:35`; same in `R/venv/.../qorqut/management/identity.py:35`). Service log (journalctl,
read): `TypeError: configured_ordubashy() got an unexpected keyword argument 'require_codex'` at `access`, on 2026-11-12,
13, 14, 23, 24, 27, across releases `project-dbf217d`, `main-1c0ae04`, `dev-1ec2ba3`, `dev-750e1cd`. Last recorded
successful `cloudflare_api_request` 2026-10-30 (51 receipts), `cloudflare_dns_records_ensure` 2 and
`cloudflare_zone_token_ensure` 1 (2026-09-27) (idempotency_receipts, read). The owner's own calls (human principal) return
before that line (inferred). How Ordubashy's Cloudflare work reached Cloudflare on 2026-11-13 (memory note says he "got in
on his own") is not checked.

How the owner's Cloudflare changes go: the owner (or a session on his word) writes Ordubashy a chat message; Ordubashy is
meant to call these tools in a selected project (read: memory `cloudflare-changes-via-ordubashy.md`; tool access rule
above).

## 4. Set-up today

| Item | Where | Mark |
| --- | --- | --- |
| Issuer (full-access) token | `QORQUT_CLOUDFLARE_PROVISIONER` or `<QORQUT_TERMINAL_WORKSPACE>/.secrets/cloudflare-token-provisioner.json` (`operations.py:87-89`); live `L/.secrets/cloudflare-token-provisioner.json` (219 B, 600; keys `name`, `purpose`, `token`) | read |
| Zone reader | env `QORQUT_CLOUDFLARE_ZONE_READER` = `~/qorqut-v1.2/config/private-files/files/qorqut/.secrets/cloudflare-token-provisioner.json` (219 B, 600, same keys) in `L/config/dashboard-1096.env`; optional `QORQUT_CLOUDFLARE_ZONE_INVENTORY` (unset) | read |
| Per-project zone tokens | saved through core `persist_settings` into a project's `.env.private.json` (`operations.py:454-462`; `ref/.../service/environment_write.py:38-46`) as `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ZONE_ID`, `CLOUDFLARE_ACCOUNT_ID` (`operations.py:26`); live: only `L/operations/.env.private.json` holds `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` (key names) | read |
| By hand | the two JSON files and the env line were placed by hand | inferred |
| Contract kind | `key` (built) would fit the issuer token | inferred |

## 5. Data and processes

No tables, no background work, no outside program. Files: the two token JSON files above. Linux only (env file of the
systemd unit). Mark: read.

## 6. Agent text

None of its own: agents learn it from the three tool descriptions (`operations.py:180-206`). No hooks, nudges or notes.
No core role text names Cloudflare (grep of `qorqut-agentic/src` and `app/qorqut/agents`, read).

## 7. Core entanglement (ref)

| path:line | What |
| --- | --- |
| `qorqut-code/tools/distribution/runtime_source.py:46,116` | excluded family and payload group `cloudflare` |
| `qorqut-code/tools/distribution/RUNTIME-CONTENTS.md:40` | says Cloudflare components are excluded |
| core helpers it imports (above) | not naming it, but it depends on their signatures |

Not in `agentic/upgrade.py:253` `SELECTION_IDS`, not in the agentic record's `selected_extensions` (`L/config/agentic-layer.json`:
`content, fastmail, paper, telegram, whatsapp`). Tests: none.

## 8. Packaging and delivery

Wheel `R/wheels/qorqut_cloudflare_compat-0.1.0-py3-none-any.whl` (10 465 B, 2026-11-23), carried over by `prepare.sh:153-157`
(not in the add-on lists of `prepare.sh`, `export-addons.py` or `addons-wheels.py`); pinned `R/build/requirements.txt:40`;
installed files equal `addons/extensions/qorqut-cloudflare-compat` (`diff -rq`, read). Not in any download. Licence: none.

## 9. What does not fit

| Need | Contract | Kind |
| --- | --- | --- |
| Tools `cloudflare_*` under id `cloudflare_compat` | rule 1 (`:363-364`) | forbids (rename id or tools) |
| Tokens in `.secrets`, private-files and Global/project Settings | rule 10; Settings readable by agents (`EXTENSION-CONTRACT.md:561`) | forbids |
| A tool that changes an outside service without approval | rule 3: held by default (`:367`) | forbids as default |
| No skill covers the tools | rule 5 / §7 every tool covered by a skill (`:224`) | forbids |
| Access check bound to Ordubashy through a core function | which core helpers may be imported is open (`:648`) | not decided |

## 10. Carry over

| What | From | To | Breaks if not |
| --- | --- | --- | --- |
| Issuer token | `L/.secrets/cloudflare-token-provisioner.json` | `private/extensions/<id>/` | no Cloudflare calls |
| Zone reader token | `L/config/private-files/files/qorqut/.secrets/…` + env line | same | zone discovery |
| Saved account id and token | `L/operations/.env.private.json` | private part (inferred) | `dns_records_ensure` finds no saved token |
| Selection entry | `L/config/extensions.json` entry 5 | registry | tools gone |

---

# D. Delivery of an extension that must not be published (ref and joined; facts only)

| Way | What works today | What would have to be built | Mark |
| --- | --- | --- | --- |
| Folder copied by hand into `<instance>/extensions/<id>/` with `delivery: downloadable` | `discover` finds any folder with `extension.yaml` there at start (`extension_registry.py:123-155`); a wrong `delivery` for the place is refused (`:147-149`); wheels must be unpacked into `deps/site/` first (`:152`, rule 14) | nothing for loading; update and removal through the app need an index entry | read / inferred |
| Private index file | `index_path` takes the trusted configuration's `extensions_index` (installation.json) instead of the file next to the app (`extension_index.py:195-200`); one file, not merged with the public one; bundle `url` is any non-empty string (`:104-119`); download is `urllib.request.urlopen(url)` (`bootstrap/extension_change.py:188-198`), and the tests use `file://` bundle addresses (`app/tests/test_extension_change.py:50-54,267`) | a way to combine a private index with the public one; nothing on live sets `extensions_index` (read: key absent in `L/config/installation.json`) | read |
| Bundle file installed from disk (format 2) | built by `tools/distribution/extension_bundle.py`; on joined also `tools/distribution/extension_release.py` writes bundles and the index with `--base-url` (`:1-26,174-178`) | no command installs a format 2 bundle without an index entry; the format 1 terminal installer accepts only `fastmail` and `telegram` (`tools/distribution/native_extension.py:21`) | read |
| Built-in carried only by the owner's build | built-in place is `<app component>/../extensions` = `src/qorqut-code/extensions/` (`extension_registry.py:57-59`; live R has google-calendar, openrouter, telegram, treg, whatsapp) | `prepare.sh` exports a public commit into `src/` and puts add-ons only into `instruction-export/extensions/` (`:133-139,170`): a step that copies a private folder into `src/qorqut-code/extensions/` is not built. The download builder excludes payloads named paper, content, cloudflare (`runtime_source.py:40-50,114-118`), so such a folder could not ride in a public download | read |
| Name checks | `extension_names.py` rule (b) and the id rule check against shipped ids only; private ids are unknown to them | – | read `tools/distribution/extension_names.py:1-25` |

Joined differs from ref only in the registry recording kept set-ups and a set-up guide (`extension_registry.py` +19 lines),
small changes in `bootstrap/extension_bundle.py` (7 lines), `tools/distribution/extension_index.py` (25), `extension_bundle.py`
(6), `extension_names.py` (6), and the new `extension_release.py`; `extension_index.py`, `extension_change.py`,
`extension_install.py` are identical (read: `diff`).

Live contract state: tables `extensions` and `extension_deliveries` hold 0 rows (read).

---

# Questions for the owner

1. Is Paper built in (only in your build), downloadable from a private index, a bundle installed from disk, or left installed by hand outside the contract?
2. The same choice for Content.
3. Is Content one extension (`content`, with the library and the eight channels as its skills) or a code extension plus separate plugin-only extensions per channel?
4. Should Paper's ten tables be converted to `paper_*` names (a conversion that is not built), or kept under their names outside the contract?
5. Should Paper service tools reach agents through Qorqbot's own tool server as `paper_*` tools, or keep the separate `outreach-paper` tool server (which the contract forbids)?
6. Should the contract gain a place for an extension's own page (Paper's embedded web app, Content's gallery), or do these stay outside the contract, or go?
7. Should the Paper service (separate program, two user units) and the Outlook browser unit become part of the extension, or stay separate programs?
8. Which roles get Paper by default: today Ordubashy and all nine active global workers hold its tool server, learning-applier not?
9. Which agents get Content: today only Atlas by plugin pin?
10. Should Content's data at `~/content-creation` (6 open sessions, datasets) move into the private part, stay where it is, or be deleted?
11. What happens to the six user-level `bazarlyk-plugin-*` skill links in the live Claude configuration folder: keep, remove, or replace with the extension's skills?
12. Is the Cloudflare helper an extension (id `cloudflare` or keep `cloudflare_compat` with renamed tools), part of core, or removed?
13. Should the Cloudflare helper's broken Ordubashy check (`require_codex`) be repaired now, inside the migration, or not at all?
14. Should Cloudflare's three tools stay without approval, or be held for approval as the contract's default says?
15. Should the empty `extensions/paper/agents` folder on live be kept, moved, or deleted before a contract `paper` can be installed?

# Not checked

- Which of the 196 Paper service operations each agent credential actually lists.
- Whether Atlas's tool list shows the 8 Content tools today (only inferred from code).
- Paper service, email engine and Outlook browser internals beyond unit lines and config key names; `/etc/systemd/system/bazarlyk-email-engine.service.d/zz-global-outreach.conf` was not readable.
- Who created `L/extensions/paper/agents` on 2026-10-28; the purpose of `L/state/paper-followups-deploy-20261028T233104Z/`.
- The `docs/` files that name Paper or Content (`docs/INSTALLATION.md`, `docs/REPOSITORIES.md`, `docs/v1.3/*`, `docs/plugin-authoring/README.md`, `docs/release/EXPERIENCE-BINDINGS.md`, `docs/EMAIL-OWNERSHIP.md`) line by line.
- How Ordubashy did Cloudflare work on 2026-11-13 although the tool fails.
- Any test run (none run); Mac and Windows behaviour (none of the three ships there).
- `addons/services/paper-service` against `~/paper-service` (not compared).
- Joined branch's set-up guide and paid-lookup code in detail.
