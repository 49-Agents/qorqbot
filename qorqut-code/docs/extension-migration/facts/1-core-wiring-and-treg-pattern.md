# 1. Core wiring and the treg pattern

Reference tree `R` = `~/qorqbot-public/worktrees/extension-migration-ref` (`dev` `a2da9f62`). Joined branch `J` =
`~/qorqbot-public/worktrees/extensions-joined` (`feature/extensions-joined`, base `484a5537`). Add-on sources
`P` = `<add-on sources>` (`project-only`, `46f3096`). Paths below are relative to `R` unless marked.
"read" = seen in the file at that line; "inferred" = from what is said.

---

## Part A. How an extension outside the contract is wired today (`dev`)

### A1. The `Extension` declaration (`qorqut-code/app/qorqut/extensions.py:366-488`) and who uses each part

Overrides found by grepping `def <name>(` in each factory module (read). WA = WhatsApp, TG = Telegram, FM = Fastmail,
TR = treg, OR = OpenRouter, GC = Google Calendar, PA = Paper, CO = Content, CF = Cloudflare helper (`cloudflare_compat`).

| Part (line) | What it is | WA | TG | FM | TR | OR | GC | PA | CO | CF |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `id` (369) | extension id | x | x | x | x | x | x | x | x | x |
| `storage()` (372) | DDL/table specs into host composition | | x | | | | | x | x | |
| `tables()` (376) | contract-only own tables; `ExtensionSet` never calls it | | | | | | | | | |
| `catalog()` (383) | operation metadata | x | x | x | x | x | | x | x | x |
| `history()` (387) | exported tables for history | | x | | | | | x | x | |
| `package_validators()` (391) | validator per plugin package | | | | | | | | x | |
| `workspace_types()` (395) | | | | | | | | x | | |
| `item_kinds()` (398) | typed references (Focus etc.) | | | | | | | x | | |
| `sources()` (402) | inbox/Focus `SourceHandler` | | | | | | | x | x | |
| `calendar_providers()` (405) | calendar adapter | | | x | | | x | | | |
| `native_connections()` (409) | managed MCP tool server attached to an agent | x | | | | | | x | | |
| `global_capabilities()` (412) | extra profile grants | | | x | | | | | | |
| `global_discovery_operations()` (416) | | x | | x | | | | | | |
| `note_derivations()` (420) | | | | | | | | x | | |
| `error_statuses()` (424) | error code -> HTTP status | | | x | x | x | | | x | |
| `operation_guards()` (428) | owner-boundary guard | | | | | | | | x | |
| `policy_rules()` (431) | before-override policy | x | x | x | x | x | | | | |
| `operation_guidance()` (435) | managed text per tool | | x | x | | | | | | |
| `signoff_outcomes()` (439) | Signoff read model | | | x | | | | | | |
| `private_signoffs()` (443) | Signoff visibility | x | | | | | | | | |
| `owner_input_sources()` (447) | owner receipt reconciliation | | x | | | | | | | |
| `owner_notifications()` (451) | owner reminder transport (max one, 564) | | x | | | | | | | |
| `reply_notifications()` (455) | owner reply cards | | x | | | | | | | |
| `assets()` (459) | dashboard JS/CSS under `/extensions/<id>/assets/` | x | | x | | | | x | | |
| `integration_adapter()` (462) | integration bearer resolver (max one, 543) | | | | | | | x | | |
| `install(runtime)` (467) | registers handlers | x | x | x | x | x | | x | x | x |
| `setup_handler()` (470) | contract set-up handler | | | | | | | | | |
| `services()` (475) | lifecycle steps (workers) | x | x | | | | | x | x | |
| `owner_routes()` (478) | `/api/root/...` routes | x | x | x | x | x | | x | | |
| `integration_routes()` (481) | `/api/integrations/<slug>/...` | | | | | | | x | | |
| `agent_routes()` (484) | `/api/agent/<id>/...` | | | | | | | | x | |
| `web(api, agent_only)` (487) | ASGI routes + framing | | | | | | | x | x | |

Sources (read): `extensions/qorqut-fastmail/qorqut_fastmail/extension.py`, `qorqut-code/extensions/{google-calendar,openrouter,telegram,treg,whatsapp}/qorqut_*/extension.py`, `P/extensions/{qorqut-content,qorqut-paper,qorqut-cloudflare-compat}/qorqut_*/extension.py`.
Not checked: extra attributes set on instances or via helper mixins (only `def` lines were grepped).

Other non-declaration methods today's code calls by name: `status()` and `change_key()` on treg/OpenRouter (`connectors.py:47-55`, `domains/settings_tools.py:280-291`), `.setup` attribute on WhatsApp (`connectors.py:58-70`) (read).

### A2. How an installation selects extensions

| Piece | Where | What it does |
| --- | --- | --- |
| Selection file | `<instance>/config/extensions.json` (native layout `instance/config/…`; live preview layout `config/…` at root) | `{"extensions":[{"factory":"qorqut_x.extension:create","config":{…}}]}` (`extensions.py:1-11`, `664-704`) |
| Loader | `extensions.py:690 select`, `707 installed_selection` | imports each named factory; import failure raises `invalid_installation` (699-700): a selected but missing package stops start (read) |
| Composition | `ExtensionSet.__post_init__` `extensions.py:497-574`; `composition/assembly.py host_assembly(…, ExtensionSet)` (via `tools/distribution/extension_names.py:42-50`) | storage, catalog, routes, sources etc. joined before freeze. `composition/catalog.py` names no add-on (grep, read) |
| Initialise | `bootstrap/initialize.py:313-339` | validates entries, `prepare_installation(workspace, selection.ids)`, writes `config/extensions.json` 0600 |
| Shipped factories (launcher) | `tools/distribution/native_launch.py:818-823` | `TREG_FACTORY`, `OPENROUTER_FACTORY`, `WHATSAPP_FACTORY`, `GOOGLE_CALENDAR_FACTORY`, `BUNDLED_FACTORIES` |
| Bundled selection at every start | `native_launch.py:826-838 select_bundled`, `841 select_treg`, `847 select_openrouter`, `866 select_whatsapp`, called `1074-1076` | appends the factory to `extensions.json` once when the runtime receipt says the wheel is there |
| New install | `native_launch.py:791-797` | WhatsApp pre-selected through `.run/initial-extensions.json` |
| Google Calendar | `native_launch.py:1084-1093` | `./qorqbot calendar-connect` runs `qorqut_google_calendar.connect` then appends its factory |
| Offline installer, stopped installation | `qorqut-code/app/qorqut/bootstrap/extension_install.py:83-203` (journal `config/extension-install.json`, phases 32, backup to `extension-backups/<id>`) | adds exactly one absent factory: schema, managed instruction update, config write; resumable with `--resume` |
| Terminal command | `./qorqbot extension-install <bundle> --sha256 … [--config …] [--resume]` (`tools/distribution/native_build.py:89-92`, copies `native_extension.py` to `runtime/extension_install.py` at 343) | `native_extension.py:21 FACTORIES` accepts only `fastmail`, `telegram`; bundle `EXTENSION.json` format 1 (`native_extension.py:47-50`) |
| WhatsApp adoption | `native_launch.py:866-899` | runs the same `qorqut.bootstrap.extension_install` with `--factory WHATSAPP_FACTORY` |
| App update | `tools/distribution/native_update.py:179` `require_completed_extension_installs`; `186-190` | update refused when `extensions.json` names any factory outside the four bundled ones (so Telegram, Fastmail, Paper, Content, Cloudflare block it) (read) |
| Contract folders | `extension_registry.py:57-59 extension_roots`, `135` | built-in = `<app>/../extensions/*/extension.yaml`, downloadable = `<instance>/extensions/*/extension.yaml` (`instance_paths.py:202-204`). A folder without `extension.yaml` is ignored (135). An id also in `extensions.json` is refused (150-151) |

Live installation (read, names/types only): `config/extensions.json` selects `qorqut_content` (config keys `schema_version`, `enabled`), `qorqut_fastmail`, `qorqut_paper`, `qorqut_telegram`, `qorqut_whatsapp`, `qorqut_cloudflare_compat`, `qorqut_google_calendar`, `qorqut_openrouter`. No treg entry, no `config/treg-key`. `extensions/paper/` and `extensions/telegram/` exist as data folders with no `extension.yaml`.

### A3. Core files that name an add-on by hand (outside the extensions' own folders)

Docs (`*.md`) left out except agent-facing texts. Grep: ids, `qorqut_<id>`, `qorqut-<id>` (read).

**Python, host (`qorqut-code/app/qorqut/`)**

| path:line | Names | What the line does |
| --- | --- | --- |
| `agentic/installation.py:31-32` `SOURCES` | content, content-library, paper, fastmail | export component per text source |
| `agentic/installation.py:34-40` `OPTIONAL` | telegram, whatsapp, content, paper, fastmail | which text sources, `imported-*` packages and bindings come in when the id is selected |
| `agentic/installation.py:107-113` | telegram, whatsapp, fastmail | where to read the connector's text (export folder or installed wheel) |
| `agentic/installation.py:239` | telegram, whatsapp, fastmail | allowed installed-distribution provenance |
| `agentic/inventory.py:16` `SOURCE_IDS` | content, content-library, paper, fastmail, telegram, whatsapp | allowed source ids |
| `agentic/inventory.py:220, 755-770` | qorqut-content, content-library | Content package import |
| `agentic/inventory.py:773-795` | paper, fastmail (`qorqut_paper/*.py`, `qorqut_fastmail/*.py`) | metadata packages `imported-<id>-metadata` |
| `agentic/inventory.py:796-811` | telegram, whatsapp | guidance packages `imported-<id>` |
| `agentic/inventory.py:864, 874, 884` | content, paper, fastmail, telegram, whatsapp | allowed selection; source -> component |
| `agentic/text.py:22-26` `INDEX_PATHS`, `93` | fastmail, paper, telegram, whatsapp | instruction index per package; import root lookup |
| `agentic/installed_sources.py:8` `CONNECTORS` | telegram, whatsapp, fastmail | wheels whose text may be read from the installed distribution |
| `agentic/managed_witness.py:29, 322` | telegram, whatsapp, content-library | source location; owner mapping |
| `agentic/upgrade.py:253` `SELECTION_IDS` | content, paper, fastmail, telegram, whatsapp, google_calendar, treg, openrouter | ids a recorded selection may hold |
| `connectors.py:19-23` `CATALOG`, `47` `KEYED`, `58-70` | openrouter, treg, whatsapp | hand-written Connections cards and their status |
| `domains/settings_tools.py:45, 243-246, 280-291` | openrouter, treg (via `connectors.KEYED`) | `settings_set extension_key`: reads a Global Settings variable and calls `extension.change_key` |
| `bootstrap/qorqbot_guide.py:126, 134-140` | OpenRouter, treg, WhatsApp | Ordubashy's guide text |
| `signoffs/privacy.py:7` | `whatsapp.send` | private job kind |
| `native_chat/opener.py:52`, `contracts.py:57`, `schema.py:94, 267`, `store.py:461` | telegram | input type / `via` value in core tables and checks |
| `composition/schema_ddl.py:609, 630` | telegram | `origin` CHECK values in core DDL |
| `extensions.py:5` | qorqut_paper | docstring example |
| `calendar/providers.py:4`, `calendar/connect.py:4`, `extension_connections.py:4` | google_calendar, fastmail, WhatsApp/treg/OpenRouter | docstrings only |
| `app/tools/check_installed_host.py:12, 49-50` | fastmail, google_calendar, treg, openrouter | expected wheels per selection |
| `app/tools/rehearse_agentic_install.py:74-76, 290-296` | content, paper, fastmail | rehearsal selection |

**Python, engines**

| path:line | Names | What |
| --- | --- | --- |
| `qorqut-code/qorqut-operations/qorqut_operations/storage/quiescence.py:197, 213, 224` | telegram | a named `telegram` writer slot in the recovery barrier |
| `qorqut-code/qorqut-operations/tools/check_installed_wheel.py:62` | qorqut_paper, qorqut_content | import check |

**Agentic package (`qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/`)**

| path:line | Names | What |
| --- | --- | --- |
| `source-instructions/index.json` (entries with `source` telegram x4, fastmail x1, whatsapp x1) | telegram, fastmail, whatsapp | aliases of add-on texts kept in core |
| `source-instructions/{telegram,whatsapp,fastmail}/…` | same | the texts (see A4) |
| `tool-instructions/index.json` (53 entries pointing into extension folders: Fastmail 27, Telegram 23, WhatsApp 3) and `messages.json:92, 119, 148, 186, 213, 225, 244, 246` | fastmail, telegram, whatsapp | tool descriptions of extension tools kept in core |
| `agentic-management/agentic.yaml:26-30`, `workflows/get-set-up.yaml:12`, `instructions/onboarding-openrouter.md` | openrouter | onboarding step |
| `agentic-management/instructions/onboarding-connect-tools.md:48-53` | OpenRouter, WhatsApp (`whatsapp_setup`), Telegram, Fastmail | onboarding text |
| `agentic-management/skills/set-up-voice-input/SKILL.md` | openrouter | Ordubashy skill |
| `imported-role-skills/agentic.yaml:159, 165`, `native/skills/owner-settings/SKILL.md:25, 54` | OpenRouter, treg | settings skill |
| `imported-role-skills/native/skills/owner-input/SKILL.md:115` | Telegram | owner-input skill |

**Dashboard (`qorqut-code/dashboard/`)**

| path:line | Names | What |
| --- | --- | --- |
| `js/connectors.js:1-113, 328-354, 417-437, 475` | whatsapp, openrouter, treg | hand-written cards, WhatsApp QR route, key form |
| `js/voice-input.js:1-305` (e.g. 73, 110, 198) | openrouter | mic, sign-in, `/root/extensions/openrouter/*` |
| `js/chat-view.js:571, 661, 881, 1139, 1301`, `css/chat-view.css:146, 212-220` | telegram, OpenRouter | Telegram bubble, mic slot |
| `js/global-chat.js:115, 274-275, 437-438`, `js/owner-timeline.js:59`, `js/attention-queue.js:140, 514` | telegram (`telegram_send`, `telegram_send_file`) | input labels and message operations |
| `js/signoffs.js:767` | WhatsApp | field label |
| `js/settings.js:49` | openrouter, treg, whatsapp | search words |
| `js/onboarding.js:55, 59` | treg | tour text "Start with treg" |
| `js/agentpane.js:77` | none by name | loads every selected extension's `assets()` from `GET /api/root/extensions` |

**Distribution, CI (`qorqut-code/tools/`, `.github/`)**

| path:line | Names | What |
| --- | --- | --- |
| `tools/distribution/runtime_source.py:40-50` `EXCLUDED_FAMILIES`, `EXCLUDED_IMPORT_ROOTS` | fastmail, telegram, paper, content, cloudflare | kept out of default download |
| `runtime_source.py:72, 74` | whatsapp, fastmail, telegram | host excludes / optional |
| `runtime_source.py:99-103` `REQUIRED_RUNTIME_ASSETS`, `107-110` `BUILT_PACKAGE_DATA` | google-calendar, treg, openrouter, whatsapp | required in the runtime |
| `runtime_source.py:115-118` `PAYLOAD_GROUPS` | telegram, cloudflare, fastmail, paper, email-engine, content | optional-only payload tokens |
| `tools/distribution/extension_names.py:36, 64-68` | via `native_extension.FACTORIES` + `native_launch.BUNDLED_FACTORIES` | shipped ids for the name rules |
| `tools/distribution/native_launch.py:791-797, 818-899, 1074-1076, 1084-1093` | treg, openrouter, whatsapp, google_calendar | selection, adoption, calendar-connect |
| `tools/distribution/native_update.py:186-190` | same four | update admission |
| `tools/distribution/native_extension.py:21` | fastmail, telegram | bundle installer |
| `tools/distribution/native_build.py:205-207` | whatsapp | helper signing path |
| `tools/distribution/check_native.py:54, 77, 83, 109-119`, `check_optional_extensions.py:35-36, 126-134`, `check_optional_extensions_probe.py:35-46` | whatsapp, telegram, fastmail, treg, openrouter | release probes |
| `tools/prepare-local.py:4-51, 97-119, 153-217, 407-425, 470-471, 484-522` | content, paper, fastmail, google-calendar, treg, openrouter, whatsapp | `--with-*` flags, wheels, selection record |
| `tools/export-unified.py:34, 105` | fastmail | `--with-fastmail` |
| `tools/ci/changes.py:24-27, 82-85` | telegram, fastmail, google-calendar, treg, openrouter, whatsapp | CI change groups |
| `.github/workflows/release-checks.yml:21, 61-74`, `macos-checks.yml:67, 118-137, 252` | telegram, fastmail, whatsapp, google-calendar, treg, openrouter | build steps and flags |

**Tests** (files naming the id, read by `grep -l`): whatsapp 14, telegram 11, treg 16, openrouter 13, google_calendar 5, fastmail 8, Paper/Content/Cloudflare 0 (across `qorqut-code/app/tests`, `tools/distribution/tests`, `tools/ci/tests`, `dashboard/tests`). Per-extension test files in `app/tests`: `test_treg_extension.py`, `test_openrouter_extension.py`, `test_whatsapp_setup.py`, `test_fastmail_readable_body.py`, `test_calendar_*.py`. Telegram also has `qorqut-code/extensions/telegram/tests/`.

Count (inferred from the tables): far more than thirteen core files per add-on for WhatsApp, Telegram and Fastmail once dashboard, distribution and CI are counted; the contract's "up to thirteen" (`docs/EXTENSION-CONTRACT.md:559`) matches roughly the Python host files alone.

### A4. Add-on agent text and how it is delivered

| Text | Path (under `qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/`) | Tokens (chars/4) |
| --- | --- | --- |
| WhatsApp guidance | `whatsapp/qorqut_whatsapp/guidance.md` | ~318 |
| Telegram skill + role texts + replies | `telegram/qorqut_telegram/optional/roles/{BRIEF-SECTION.md,CONNECTOR.md,skills/telegram-owner-communication/SKILL.md}`, `resources/telegram-replies.md` | ~5,105 |
| Fastmail provider guide | `fastmail/qorqut_fastmail/resources/email-management/providers/fastmail.md` | ~2,036 |
| Paper, Content | not here; read from their own export components (`agentic/installation.py:31-32`, `inventory.py:755-795`) | not measured |

Mechanism (read): `qorqut_agentic/behavior/sources.py:17-36` maps `(source, path)` aliases from `index.json` to these files; `agentic/inventory.py:11` uses them; `agentic/installation.py:114` passes `CORE | (selected & OPTIONAL)` to `inventory_sources`, so a source's package (`imported-telegram`, `imported-whatsapp`, `imported-fastmail-metadata`, …) is built only when its id is in `extensions.json`; `managed_witness.py:322-323` marks a source `enabled` only when its owner is selected. Adding a selected connector later goes through `extension_install.py` (`managed_plan.prepare(..., install_extensions=True)`, line 117) which writes the managed instruction update.

---

## Part B. What the contract loader accepts and refuses

### B1. Declaration parts for a contract extension (`dev`; identical on `J`, `J:…/extension_registry.py:179`)

Rule: `extension_registry.py:176-180` `CONTRACT_PARTS = {"catalog","install","services","setup_handler","tables"}`; anything else overridden -> "refused until built" with `NOT_YET` (180), found by `_unused_parts` (`268-272`) at `_loaded` (`319-320`); `storage()` -> `NO_TABLES` (`159`, `318`).

| Part | Verdict | Line |
| --- | --- | --- |
| `catalog` | accepted; every tool must start `<id>_` and be declared once | 322-328; registered set must equal declared, no core name, `install_code` 446-469 |
| `install` | accepted; runs against `_InstallView` = full runtime with a collecting registry | 413-422, 447 |
| `services` | accepted; gated to `ready` + on for one agent | `extension_setup.py:1-7` (`GatedService`) |
| `setup_handler` | accepted | `extensions.py:470` |
| `tables` | accepted; `<id>_` names, add-only | `composition/extension_tables.py`, `extension_registry.py:224-237` |
| `storage` | refused (forbidden by contract §10 rule 11: "`storage()` stays refused") | 318 |
| `history`, `package_validators`, `workspace_types`, `item_kinds`, `sources`, `calendar_providers`, `native_connections`, `global_capabilities`, `global_discovery_operations`, `note_derivations`, `error_statuses`, `operation_guards`, `policy_rules`, `operation_guidance`, `signoff_outcomes`, `private_signoffs`, `owner_input_sources`, `owner_notifications`, `reply_notifications`, `assets`, `integration_adapter`, `owner_routes`, `integration_routes`, `agent_routes`, `web` | refused until built | 176-180, 268-272 |
| `native_connections` (own tool server) | also forbidden by contract §10 rule 2 | `EXTENSION-CONTRACT.md:365-366` |
| a tool for installing/setting up/switching itself | forbidden §10 rule 5 | `EXTENSION-CONTRACT.md:370-371` (not checked by code) |

Plugin part (read, `extension_contract.py:57-63`, `extension_package.py:1-8`): skills, `instructions/*.md`, workflows, `hooks.yaml` (points `start, owner_message, after_tool, stop, timed`), `records.yaml` (bases `task, story, customer`) — all accepted and built. No symbolic links (`_link_findings`, 352).

### B2. Set-up kinds

| Kind | Manifest accepted | Built |
| --- | --- | --- |
| `none` | yes (`extension_contract.py:57`) | yes (`extension_setup.py:164`) |
| `key` | yes, needs `setup.fields` (256-259) | yes: `KeySetup` (`extension_setup.py:35-114`) stores `private/extensions/<id>/setup.json`; card form in `dashboard/js/extension-cards.js` |
| `sign-in` | yes | no: handler interface has `open_url` (`extensions.py:321`) but the card says "not available yet" (`dashboard/js/extension-cards.js:4, 57`) |
| `pairing` | yes | partly: owner image route `GET /api/root/connections/<id>/image` (`extension_connections.py:37`, `extension_setup.py:209`) exists; card says not available yet (`extension-cards.js:57`) |

### B3. Can a contract extension …

| Question | Answer | Evidence |
| --- | --- | --- |
| add an HTTP route | no (refused until built) | `owner_routes`/`integration_routes`/`agent_routes`/`web` not in `CONTRACT_PARTS` |
| ship dashboard files | no (refused until built); today's extensions use `assets()` served at `/extensions/<id>/assets/` and loaded by `dashboard/js/agentpane.js:74-90`. Contract §10 rule 13 allows files "only for something the card cannot show" | `extensions.py:279-296, 634-649` |
| define an approval kind with its own executor | partly: a tool's `OperationDescriptor` may carry `supports_signoff`, `prepare`/`apply`/`external`, `default_mode` `allow/signoff/deny` (`qorqut-operations/qorqut_operations/application/registry.py:73-129, 187-188`), so the generic Signoff and the tool's own `apply` work (inferred from the registry fields; no contract fixture holds one on `dev`). `policy_rules`, `signoff_outcomes`, `private_signoffs` refused | 176-180 |
| its own approval card | no: custom cards register through `registerSignoffRenderer` from extension assets (`dashboard/js/signoffs.js:316-324`), and `assets` is refused | |
| attach a tool server to an agent | no: forbidden §10 rule 2 and `native_connections` refused | |
| run a helper binary | not refused by the loader: `services()` may start anything; bundles keep execute bits (`bootstrap/extension_bundle.py:44-45`, `tools/distribution/extension_bundle.py:130, 201-203`). No platform-specific helper example exists (inferred) | |
| raise a notification to the owner | no dedicated path: `owner_notifications`, `reply_notifications`, `sources` refused. A Signoff from a held tool reaches the owner (inferred) | |
| read another extension | `requires.extensions` declares a dependency (`EXTENSION-CONTRACT.md:195`, `extension_registry.py:500-510`). On `dev` no API between extensions. Every `code/` folder is on `sys.path` (`extension_registry.py:293-296`), so importing another's package is not stopped (inferred). On `J`: the paid-lookup door, B4 | |
| import Qorqbot modules | not decided (contract §15 "Not decided" 2). Used by the fixtures and treg: `qorqut.extensions`, `qorqut.extension_contract.SetupField`, `qorqut.extension_setup.KeySetup`, `qorqut_operations.application{,.catalog,.plans,.registry}`, `qorqut_operations.contracts`, `qorqut_operations.storage.{assembly,specs}` (fixtures under `qorqut-code/app/tests/fixtures/extension-contract/`). treg on `J` also reads `runtime.database` and `runtime.resolver` (`J:…/treg/code/qorqut_treg/operations.py:181, 194`); `_InstallView` passes every runtime attribute (`extension_registry.py:413-422`) | |

### B4. Where the joined branch differs

| Part | `J` | File |
| --- | --- | --- |
| `setup.guide` manifest field | accepted with kinds `key`, `sign-in`, `pairing`; text under `instructions/`; given to Ordubashy by `extensions_setup` while not ready | `J:qorqut-code/app/qorqut/extension_contract.py:580 read_guide, 796 _guide_findings` |
| `extensions_setup` action `give` | Ordubashy hands in `key` values; held in memory ≤1 min, never in the plan | `J:…/extension_operations.py:50, 160 hold, 253 external_setup` |
| `runtime.paid_lookups` | new runtime attribute a contract extension may call | `J:…/extension_lookups.py`, `J:…/service/runtime.py:81, 803` |
| spend approval | host operation `paid_lookups_spend_approval` held for every role | `J:…/spend_approval.py`, `J:…/composition/policy.py:154, 311-313` |
| `CONTRACT_PARTS` | unchanged | `J:…/extension_registry.py:179` |

---

## Part C. The treg conversion on the joined branch, as a recipe

Commits (read): `070bc4ea` (conversion), `448d26f7` (review corrections, carry-over rewritten), `79ae52f9`, `2fa9d5f3`, `18ef052f`, `033ac427`, `1e7cf3fe` (treg fixes), `77e59e77` (`setup.guide`), plus joins `4c63c9b3`, `9b7ea02a`.

### C1. Steps

| # | What was done | Evidence |
| --- | --- | --- |
| 1 | Folder reshaped: `pyproject.toml` and `qorqut_treg/` moved under `code/`; `extension.yaml`, `plugin/skills/treg/SKILL.md`, `plugin/instructions/setup.md` added; `LICENSE`, `LICENSES/`, `RELEASE-LICENSES.json`, `README.md` stay at the top | `git show --stat 070bc4ea`; `J:qorqut-code/extensions/treg/` |
| 2 | Manifest: `contract 1`, `id treg`, `version 1.0.0`, `delivery built-in`, `platforms [linux, mac, windows]`, `requires.qorqbot ">=1.7.0"`, `code.factory qorqut_treg.extension:create`, `setup.kind key`, one field `key` (secret), `setup.guide instructions/setup.md`, `agents.allowed` and `on_after_setup` `[ordubashy, global-worker]` | `J:qorqut-code/extensions/treg/extension.yaml` |
| 3 | Declaration cut to contract parts: kept `catalog`, `install`; added `setup_handler` (`KeySetup`), later `tables` (`treg_calls`, from `ae470c0f`). Dropped `policy_rules` (role allow-list `ROLES`, now `agents.allowed`), `owner_routes` (`POST /root/extensions/treg/key`), `error_statuses` (`invalid_key: 422`), `status()`, `change_key()` | `R:qorqut-code/extensions/treg/qorqut_treg/extension.py:28, 40-75` vs `J:…/code/qorqut_treg/extension.py`; `git diff -M 484a5537 070bc4ea` on `operations.py` |
| 4 | Key moved from `config/treg-key` (`R:…/qorqut_treg/config.py:29, 51`) to `private/extensions/treg/setup.json` via `KeySetup`; ceiling moved from the selection entry's `config.lookup_ceiling_usd` to `private/extensions/treg/settings.json` (`J:…/code/qorqut_treg/config.py`). Default ceiling 0.10 -> 1.00 (`1e7cf3fe`) | |
| 5 | `create(config)` refuses any configuration | `J:…/code/qorqut_treg/extension.py` (end) |
| 6 | Deleted from core: treg card entry and `KEYED` membership (`connectors.py`), treg card UI (`dashboard/js/connectors.js` icon, text, key button), `select_treg` (`native_launch.py`), `--with-treg` and `TREG` wheel (`prepare-local.py`, both workflows), `"treg": ("qorqut-treg",)` (`check_installed_host.py`) | `git show 070bc4ea` |
| 7 | Changed in core: `settings_tools.py:45-47` description now says treg's key is not set there (`extension_key` refuses treg because `KEYED` lost it); `qorqbot_guide.py:134-141` and `owner-settings/SKILL.md:25, 49-51` say the key goes on the card or to Ordubashy via `extensions_setup give`; `agentic/upgrade.py:253` keeps `treg` in `SELECTION_IDS` for old bindings; `runtime_source.py:99-103` requires the folder files instead of a pyproject, and `extension_folder_project` skips building a wheel from `code/pyproject.toml`; `extension_names.py` finds packages under `code/`; `ci/changes.py:26` comment | `git show 070bc4ea` |
| 8 | Left unchanged in core: `dashboard/js/onboarding.js:61, 65` ("Start with treg … Add your key in Settings under Extensions"), `dashboard/js/settings.js:49` search words, `qorqbot_guide.py:126` list, `upgrade.py:255` id | `J` grep |
| 9 | Registry/start addition so a carried-over key reads `ready`: `recorded_now()` (`J:…/extension_registry.py:627`), `ExtensionSetups.kept_new()` (`J:…/extension_setup.py:165`), called after `sync` (`J:…/service/runtime.py:279`) | `git show 070bc4ea` |
| 10 | Tests stayed in core: `qorqut-code/app/tests/test_treg_extension.py` (+375/−92 over the range), `tools/distribution/tests/test_native_launch_treg.py` (+195), plus `test_extension_runtime.py`, `test_extension_setups.py`, `test_connectors.py`, `test_settings_tools.py`, dashboard tests. No `extensions/treg/tests/` | `git diff --stat 484a5537..HEAD` |
| 11 | Onboarding: the agentic onboarding has no treg step on either tree (`get-set-up.yaml` has only OpenRouter); the dashboard tour text still names treg | |

### C2. Carry-over of an installation that already had treg (exact code)

- Where: `J:qorqut-code/tools/distribution/native_launch.py:904-968 migrate_treg(root)`, helpers `_private_directories` (~813), `_write_private`, `_old_treg_key` (~860), `_old_treg_ceiling`, `_kept_key` (~878), message `TREG_CARRY_FAILED` (~809).
- When: in the launcher's `initialize()`, for an existing installation after `ensure_context_repository` (`737`) and for a new one at the end (`753`). The comment at `735-736` says an update runs this `initialize` too, before the update admission check reads the selection.
- What it reads: `instance/config/extensions.json` entries whose factory is `qorqut_treg.extension:create`; `instance/config/treg-key` only if a private regular 0600 file owned by this user, ≤4096 bytes, matching `[A-Za-z0-9._~+/=:-]{16,2048}`.
- What it writes: `instance/private/extensions/treg/setup.json` = `{"key": …}` only if absent; `settings.json` = `{"lookup_ceiling_usd": x}` only if the old entry had a valid ceiling and the file is absent. Directories 0700, files 0600, temp file + rename + fsync. Then every old-factory entry leaves `extensions.json` (mode kept). Then `treg-key` is unlinked only when `_kept_key(folder)` confirms `setup.json` holds a key.
- Second run: no old entry and no `treg-key` -> returns False, does nothing; existing `setup.json`/`settings.json` are never overwritten.
- Failure: nothing raises; any `OSError`/`ValueError` or a non-private folder sets `failed`, prints `TREG_CARRY_FAILED` on stderr, and the start goes on; what is left is retried next start. An unreadable key file (wrong mode) is never carried and never removed, so the line prints at every start (inferred from 935-965).
- Status afterwards: service start `sync` records the `treg` row as `not_set_up`, then `kept_new` asks `KeySetup.status()`, which reads `setup.json` -> `ready` (no call to treg).
- Update admission: `J:…/native_update.py:187-192` accepts the old treg factory so the update is not refused.
- Not covered (inferred): an installation started without `native_launch.py` (dev-style, e.g. the live preview layout with `config/` at the root) gets no carry-over; if it still selected `qorqut_treg`, `extensions.select` would fail to import it once the package moved under `code/` (`extensions.py:697-700`), and the folder would be refused as "also selected" (`extension_registry.py:150-151`). The live installation does not select treg (read).

### C3. Cost in changed lines

| Scope | Files | Lines |
| --- | --- | --- |
| `070bc4ea` | 54 | +1034 / −535 |
| `448d26f7` (review corrections, mostly carry-over) | 8 | +219 / −92 |
| treg folder over the whole range | 13 | +667 / −463 |
| treg's two test files over the range | 2 | +478 / −92 |
| whole branch (includes hand-in, door, release, spend) | 92 | +4927 / −863 |

### C4. Other things on the joined branch a conversion can use

| Piece | Two lines | File |
| --- | --- | --- |
| Key hand-in by Ordubashy | `extensions_setup` action `give` passes `key` values to the set-up's `accept`; values held in memory under a reference, never stored in the plan, dropped after a minute. No approval card | `J:qorqut-code/app/qorqut/extension_operations.py:50, 160, 253` |
| `setup.guide` | Manifest names one `instructions/*.md`; Ordubashy gets it from `extensions_setup status/start` while not ready, even when off for him. Checked by checker and at start | `J:…/extension_contract.py:580, 796`; `J:qorqut-code/extensions/treg/plugin/instructions/setup.md` (~231 tokens) |
| Paid-lookup door | `runtime.paid_lookups.provide(id, …)` by a provider; a caller that is `ready` and `requires` the provider buys from `external` or a service, never holding the key. Every buy logged in `treg_calls` | `J:…/extension_lookups.py`; fixture `J:qorqut-code/app/tests/fixtures/extension-contract/lookupuser/` |
| Release command | `tools/distribution/extension_release.py --output … --wheels …` builds every downloadable bundle per platform and `extensions-index.json`; reproducible bytes. No release step runs it | `J:qorqut-code/tools/distribution/extension_release.py:1-25` |
| Wheel platform check | Bundle builder refuses a wheel whose platform tag is not the bundle's or `any`; install judges Python/libc later | `J:…/bootstrap/extension_deps.py:105 built_for`; `J:qorqut-code/tools/distribution/extension_bundle.py` |
| Spend approval | Tool's `prepare` names `paid_lookups_spend_approval` via `policy_effect` when the most it could spend > 1.00 USD; always a Signoff, no override can allow | `J:…/spend_approval.py`; `J:…/composition/policy.py:154, 311-313` |

---

## Part D. The general conversion recipe and its open ends

### D1. Ordered steps any conversion has to do

| # | Step | treg shows how? |
| --- | --- | --- |
| 1 | Owner decides built-in or downloadable | yes (built-in) — decision recorded nowhere as the owner's for treg (inferred: manifest only) |
| 2 | Reshape folder: `extension.yaml`, `README.md`, `plugin/`, `code/qorqut_<id>/`; id fits `^[a-z][a-z0-9_]{0,31}$` | yes |
| 3 | Cut the declaration to `catalog/install/services/setup_handler/tables`; replace role policy with `agents.allowed`; drop routes and error maps | yes, for a tools-only extension |
| 4 | Move tool texts and guidance into a skill whose `read_for` covers `<id>_*` | yes (new skill, ~242 tokens; treg had no text before) |
| 5 | Set-up via a handler (`KeySetup` for `key`) writing `private/extensions/<id>/` | yes for `key` |
| 6 | Own tables as `tables()` named `<id>_…` | only a new empty table (`treg_calls`) |
| 7 | Remove the id from every core hand-named list (A3) | partly: onboarding tour, settings search, guide list left |
| 8 | Change build: runtime_source required files, no wheel, prepare-local flags, CI workflows | yes (built-in only) |
| 9 | Carry over existing installations: old selection entry out, private files into `private/extensions/<id>/`, status rebuilt at start | yes, launcher layout only |
| 10 | Update admission accepts the old factory | yes |
| 11 | Move tests | no (tests stayed in `app/tests`) |
| 12 | Remove the extension's text from `source-instructions/` and `tool-instructions/` | not shown (treg had none) |

### D2. Not shown by any conversion yet

| Gap | Today's need (examples) | Contract status |
| --- | --- | --- |
| Tables that already exist with data, from `storage()` | Telegram, Paper, Content | `storage()` refused; renaming or adopting existing tables not built; update may not change tables (§10 rule 11) |
| `sign-in` or `pairing` set-up | WhatsApp (pairing), Google Calendar / OpenRouter (sign-in) | card not built (`extension-cards.js:57`) |
| Helper binary per platform | WhatsApp `whatsapp-personal` | loader does not refuse it; no example; contract says `code/` holds its source |
| Approval kind with custom card / private Signoff | WhatsApp `whatsapp.send`, Fastmail | `assets`, `signoff_outcomes`, `private_signoffs` refused |
| Tool server attached to an agent | WhatsApp, Paper (`native_connections`) | forbidden §10 rule 2 |
| Dashboard code | WhatsApp, Fastmail, Paper `assets()`; OpenRouter `voice-input.js` in core | refused until built |
| HTTP routes | all but GC and CF | refused until built |
| Background poller / service with anchors | WhatsApp, Telegram, Paper, Content | `services` accepted, gated; no real one converted |
| Text in `source-instructions/` and `tool-instructions/` | Telegram (~5,105 tokens), Fastmail (~2,036), WhatsApp (~318) + 53 tool-description entries | conversion path not shown; aliases may never be deleted (`source-instructions/README.md`) |
| Extension outside the public repository | Paper, Content, Cloudflare helper | contract says same shape (§5); nothing built for a private built-in |
| Downloadable rather than built-in | Telegram, Fastmail (today bundle files) | contract path built (`extension_change.py`), not used by a real extension |
| Data folder already at `<instance>/extensions/<id>/` | live has `extensions/paper/`, `extensions/telegram/` | an install of that id moves the existing folder to `extension-backups/<change>/<id>` (`bootstrap/extension_change.py:333-335`); today ignored because no `extension.yaml` (`extension_registry.py:135`) |
| Inbox/Focus sources, owner notifications, owner-input reconciliation | Telegram, Paper, Content | refused until built |
| Core tables/enums with the id (`'telegram'` in `native_chat` CHECKs, `quiescence.telegram`) | Telegram | not addressed |
| Carry-over for installations not started by `native_launch.py` | live preview layout | not shown |
| Calendar provider | Google Calendar, Fastmail | `calendar_providers` refused |

---

## Questions for the owner

1. For each of today's extensions, which kind is it: built in, or downloadable (contract §2 leaves it to you)?
2. Should the loader be extended to accept more declaration parts (routes, dashboard files, inbox sources, calendar providers, Signoff cards, notifications), or should extensions that need them stay outside the contract, or be split into a contract part and a legacy part?
3. Where should carry-over code live for each conversion: in the desktop launcher (as treg's), in the service start (so every layout gets it), or in a one-off script run per installation?
4. For extensions with tables that already hold data under non-`<id>_` names: rename them in a carry-over, keep them under the old `storage()` path, or start new `<id>_` tables and copy rows?
5. Which Qorqbot modules may an extension's code import (contract §15, not decided): only the ones the fixtures use, also `runtime.database`/`runtime.resolver` as treg does, or a list to be written?
6. treg's tools now reach no agent before a key is set (a builder's choice, contract `J` §15 "written by the builder" 1): keep, or allow its free search tools without a key?
7. For the live `extensions/paper/` and `extensions/telegram/` data folders: move them into `private/extensions/<id>/` in a carry-over, or leave them and accept that an install of that id moves them to a backup?
8. The texts kept in core (`source-instructions/`, `tool-instructions/`, onboarding steps naming treg/OpenRouter/WhatsApp): move each into its extension's plugin part, or keep the core copies?
9. Should converted extensions' tests move into `extensions/<id>/tests/` (contract §5) or stay in `qorqut-code/app/tests/` as treg's did?

## Not checked

- The outside add-ons' declarations were read only at the `def` level; their instance attributes, routes and tables were not opened.
- `qorqut/composition/assembly.py`, `extension_hooks.py`, `extension_records.py`, `bootstrap/extension_tables.py` and `extension_deps.py` were not read line by line; their acceptance comes from the contract text and `extension_registry.py`.
- No test was run; no live process was looked at; the live database was not opened.
- The joined branch's `extension_operations.py` hand-in and `extension_lookups.py` were read only at their docstrings and signatures; `extension_release.py` only its docstring.
- Windows/Mac behaviour of `migrate_treg` and of bundles was not checked.
- Docs (`*.md` under `qorqut-code/docs/`, `services/`) that name add-ons were not tabled.
- `services/email-engine/` (Fastmail's engine) and `services/paper-service` were not opened.
- Whether `default_mode="signoff"` plus `supports_signoff` on a contract tool actually stages and executes end to end was not traced.
