# Facts 2: WhatsApp and Telegram

Reference tree `R` = `~/qorqbot-public/worktrees/extension-migration-ref` (`dev` `a2da9f62`). Joined branch `J` =
`~/qorqbot-public/worktrees/extensions-joined` (`5a05f3ab`, base `484a5537`). Live `L` =
`~/qorqbot-public/previews/pr11/full-instance` (the service sees it as `~/qorqut-v1.2`; read from
`/proc/<pid>/fd` of the live service, pid 4026209). Paths below are relative to `R/qorqut-code/` unless they start
with `R/`, `J/`, `L/` or `/`. Tokens = characters / 4. **read** = seen at `path:line`; **inferred** = reasoned, source given.

Contract parts the loader accepts from a code part today, on `dev` and on `J` alike: `catalog`, `install`, `services`,
`setup_handler`, `tables` (`app/qorqut/extension_registry.py:179`; `J` same line). Any other overridden part is refused with
"Its code uses …, which this version of Qorqbot does not take from an extension yet" (`extension_registry.py:180,268-272,
319-320`); an overridden `storage()` is refused (`extension_registry.py:159,317-318`). Folders without `extension.yaml` are
not seen (`extension_registry.py:134-135`); an id also selected in `config/extensions.json` is refused
(`extension_registry.py:150-151`).

---

# WhatsApp

## 1. Identity

| Item | Fact | Source |
| --- | --- | --- |
| Id | `whatsapp` (class attribute) | read `extensions/whatsapp/qorqut_whatsapp/extension.py:61` |
| Folder | `extensions/whatsapp/` (package directly in the folder, no `code/`, no `extension.yaml`) | read (listing) |
| Package / distribution | `qorqut_whatsapp` / `qorqut-whatsapp` 0.1.0, depends `qorqut-core==1.3.0.dev0` | read `extensions/whatsapp/pyproject.toml:8-12` |
| Factory | `qorqut_whatsapp.extension:create`, refuses any non-empty config | read `extension.py:111-114`; `tools/distribution/native_launch.py:820` |
| Id rule | Passes (lowercase letters, ≤32) | inferred from contract §5 |
| Tool names | `whatsapp_send`, `whatsapp_setup` (Qorqbot registry), `whatsapp_read` (helper's own MCP server) — all start `whatsapp_` | read `operations.py:24`, `setup.py:464`, `binding.py:27` |
| Tables | None of its own in Qorqbot's store | read (no `storage`/`tables` in `extension.py`) |
| Other names not covered by the naming rules | background program `whatsapp.send`, queue `whatsapp` (`extension.py:28-33`, `operations.py:25`); MCP server name `whatsapp-personal` (`binding.py:26`); skill-less guidance alias `qorqut_whatsapp/guidance.md` | read |
| Clash | None with `<id>_` rules found | inferred from the names above |

## 2. Code part: what it declares

| Part | Where | Accepted by contract loader (`dev` and `J`) |
| --- | --- | --- |
| `catalog()` — `whatsapp_send` (compound, mcp), `whatsapp_setup` (records, mcp) | `extension.py:66-68` | Yes (`extension_registry.py:179`) |
| `policy_rules()` — `whatsapp_send` → `signoff` only for Ordubashy at Global with a non-deny grant; `whatsapp_setup` → Ordubashy only | `extension.py:20-23,70-71`; `setup.py:532-536` | No (`extension_registry.py:179-180`) |
| `global_discovery_operations()` — `whatsapp_send` | `extension.py:73-74` | No |
| `private_signoffs()` — Signoff visible only to the bound Ordubashy | `extension.py:76-82` | No |
| `native_connections()` — attaches the helper's MCP server `whatsapp-personal` (tool `whatsapp_read`) to role `ordubashy`, with orientation and guidance text | `extension.py:84-86`; `binding.py:165-182` | No; also forbidden by contract rule 2 (§10) |
| `assets()` — `whatsapp.js`, `whatsapp.css` (Signoff card renderer) | `extension.py:88-89`; `qorqut_whatsapp/assets/whatsapp.js:13-27` | No |
| `install(runtime)` — registers `whatsapp_send`, background program `whatsapp.send` (`runtime.programs.register`, outside the collected registry), receiver, setup, `whatsapp_setup` | `extension.py:91-97` | `install` yes; the program registration goes to `runtime.programs`, which `_InstallView` passes through unchecked (`extension_registry.py:412-422`) — inferred |
| `services()` — `whatsapp_receiver` (setup object owning receiver child and pairing child), start/stop before `background` | `extension.py:99-104` | Yes, but contract code wraps it in `GatedService` (runs only when `ready` and on) (`extension_setup.py:232-314`); today it starts whenever a linked binding exists (`receiver.py:37-39`) |
| `owner_routes()` — `GET/POST /api/root/extensions/whatsapp/setup`, `GET …/qr` | `routes.py:1-6,232-256` | No |
| `setup_handler()` | not declared | — |
| Command line | `python -m qorqut_whatsapp install-reader --instance --agent`, `pair --instance` | `__main__.py:56-74` | Not a declaration part; contract has none |
| Launcher step | `native_launch.py:792-796` (new install selects factory), `:866-893` `select_whatsapp` (adopts for existing installs via `qorqut.bootstrap.extension_install --factory … --bundle-sha256`), called `:1076` | Not a contract part |
| Hard-coded card | `app/qorqut/connectors.py:19-24,57-69,110` | — |

## 3. Tools

| Tool | Held for approval | Who has it today, mechanism |
| --- | --- | --- |
| `whatsapp_send` | Yes: Signoff, category `internal_change`, durable job `whatsapp.send` | Ordubashy only: extension policy (`extension.py:20-23`) + profile override `whatsapp_send: signoff` written by setup through `permissions_set` (`setup.py:414-431`). Live: Ordubashy override `signoff` (read `L/operations/agents/ordubashy/agent.yaml:46`, profile row); no other agent has it |
| `whatsapp_setup` | No (`setup.py:476-478,485`) | Role `ordubashy` (policy `setup.py:532-536`) and handler checks the configured coordinator in person (`setup.py:491-501`). Live: allowed in Ordubashy `.claude/settings.json` |
| `whatsapp_read` | No (read-only) | MCP server attached for role `ordubashy` whose agent id equals the binding's `agent_id` (`binding.py:165-182`). Live: `enabledMcpjsonServers` has `whatsapp-personal` in Ordubashy's settings (read, key names only) |

3 tools; 1 held.

## 4. Set-up today

| Step | Fact | Source |
| --- | --- | --- |
| Who starts | Ordubashy (`whatsapp_setup start`) or owner (card button "Link phone" → `POST …/setup {"action":"link"}`, which uses the configured Ordubashy) | read `setup.py:507-512`; `routes.py:220-229`; `dashboard/js/connectors.js:351-354,417-418` |
| Bind | `install_reader`: copies bundled helper to `runtime/connectors/whatsapp-personal/<sha[:40]>/whatsapp-personal` (0700), writes `config/whatsapp-personal.json` v1 (0600) with agent id, binary, sha256, socket | read `__main__.py:14-40` |
| Marker | `private/whatsapp-setup.json` (0600) while the app finishes | read `binding.py:51-53`; `setup.py:274-277` |
| Pairing | Helper child `serve --pair --pair-only`; writes rotating `private/whatsapp/pair.png`; log `private/whatsapp/pair.log`; QR only (`GetQRChannel`), no phone-number code | read `setup.py:211-228`; `native/main.go:137-139,186-207` |
| What the owner sees | Card shows `<img src=/api/root/extensions/whatsapp/qr?v=n>` plus three phone steps; card polls the setup route while `linking`/`finishing` | read `connectors.js:37-40,108-113,341-349` |
| Finish (automatic) | Secret `private/whatsapp-personal-send.key` (64 hex chars, 0600); receiver restarted with managed-send socket; account ref read (waits up to 60 s); binding rewritten as v2; system worker registered; grant on Ordubashy profile; Ordubashy session restarted with a notice; up to 8 attempts 15 s apart | read `setup.py:79-82,304-367` |
| Time-outs | Expiry detected from `pairing ended (timeout)` in `pair.log` | read `setup.py:246-253`; `native/main.go:205-206` |
| Re-linking | Linked to another phone account → scan rebinds `account_ref` (`setup.py:341-347`); linked for another Ordubashy → refused (`setup.py:162-163`); no disconnect/unlink action exists (`routes.py:222`, `setup.py:189-195`) | read |
| Env / settings | None; helper env sets HOME/XDG/TMPDIR to the data folder (`receiver.py:11-13`) | read |
| Contract kind | `pairing` (example manifest in contract §6 uses exactly this) | read `docs/EXTENSION-CONTRACT.md:167-183` |
| Kind built? | Partly: `SetupHandler.image()`, `SetupStatus.image`, `ExtensionSetups.image` and route `GET /api/root/connections/<id>/image` exist (`app/qorqut/extensions.py:313-363`; `extension_setup.py:208-224`; `extension_connections.py:37`); the card says "Setting this up from Qorqbot is not available yet." for `sign-in`/`pairing` (`dashboard/js/extension-cards.js:17,57`; same in `J`) | read |

### What a `pairing` kind needs to carry WhatsApp (facts from today's code)

| Need | Today |
| --- | --- |
| Start bound to one agent | `SetupStart.agent_id` exists (`extensions.py:333-339`); WhatsApp needs the configured Ordubashy even when the owner starts (`routes.py:226-229`) |
| A long-running child process during pairing, under the service | `setup.py:211-228`, stopped with the service step (`setup.py:104-112`) |
| Rotating image, re-fetched | PNG replaced atomically by the helper (`native/main.go:48`); card re-reads with a version counter (`connectors.js:108-113,337`) |
| Two in-progress states | `linking`, `finishing` (`setup.py:44-56`); contract has only `setting_up` (§3) |
| Distinct failure notes | `expired`, `pair_failed`, `finish_failed`, `damaged`, `read_only` (`setup.py:45-56`) |
| After-pairing work outside the extension's own files | grant on an agent profile (`setup.py:414-431`), system worker (`setup.py:401-405`), restart of Ordubashy's session with a first message (`setup.py:446-459`) |
| A "partly ready" state | `connected` with `send_ready` false (`setup.py:147-148`; card "Finish setup" `R/qorqut-code/dashboard/tests/connectors-model.test.js:71`) |
| Resume after a restart | marker file drives it (`setup.py:97-102,142-146`) |
| Secret never in a tool result | QR, its path and content kept out of results/logs (`setup.py:6-10`); contract rule 7 says the same |

## 5. Data and processes

| Item | Fact | Source |
| --- | --- | --- |
| Helper | Go program `whatsapp-personal` (whatsmeow), GPL-3.0-only, built by `extensions/whatsapp/tools/build.py`: Linux x86-64 in Go image pinned by digest (`build.py:23`), Go `go1.27.2` (`:24`); macOS arm64 natively (`:25,31-46`); module checksums in `native/go.sum`; helper sha256 written to `build.json` (`build.py:122-127`) | read |
| Shipped | Inside the `qorqut-whatsapp` platform wheel at `qorqut_whatsapp/bin/whatsapp-personal` (`pyproject.toml:19`; `tools/distribution/runtime_source.py:105-109`) | read |
| Pinned at use | Binding stores sha256; checked before every launch (`binding.py:178-180`); launcher passes the wheel's sha256 to the installer (`native_launch.py:883`) | read |
| Processes | Receiver child `serve --data-dir … --socket run/wa/read.sock [--managed-send-socket run/wa/send.sock --managed-send-secret-file …]`, new session, child of the service (`receiver.py:30-67`); pairing child (`setup.py:222`); MCP child `mcp --socket …` launched by the agent client (`binding.py:182`) | read |
| Kept running | No OS service; started by service step `whatsapp_receiver`; same on Linux, Mac; Windows runs in WSL (contract §6 platforms) | read `extension.py:103`; inferred for Windows |
| Socket path limit | 108 bytes Linux, 104 Mac; long instance paths refused | read `binding.py:70-76`; `setup.py:182-183` |
| Live process | pid 4028151 holds `private/whatsapp/session.sqlite3`, `messages.sqlite3`, `reader.lock`, `logs/whatsapp/receiver.log` | read `/proc` |
| Tables in Qorqbot store | None of its own. Uses core `signoffs` and `jobs` | read |

Live files (`L/`, `ls`/`find` only):

| Path | Mode | Size |
| --- | --- | --- |
| `config/whatsapp-personal.json` (v2 binding; keys `version, agent_id, binary, sha256, socket, managed_send{socket, secret_file, account_ref}`) | -rw------- | 586 |
| `private/whatsapp-personal-send.key` | -rw------- | 64 |
| `private/whatsapp/` | drwx------ | |
| `private/whatsapp/session.sqlite3` / `-wal` / `-shm` | -rw------- | 8,159,232 / 4,058,232 / 32,768 |
| `private/whatsapp/messages.sqlite3` / `-wal` / `-shm` | -rw------- | 8,417,280 / 4,136,512 / 32,768 |
| `private/whatsapp/reader.lock` | -rw------- | 0 |
| `private/whatsapp/pair.log` | -rw------- | 516 |
| `private/whatsapp/tmp/` (empty) | drwx------ | |
| `private/whatsapp-personal/` (earlier hand set-up: `session.sqlite3` 8,732,672, `messages.sqlite3` 8,663,040, wal/shm, `reader.lock`, 3 `pair-2026101[8]-*.png` ~1.6 KB, 2 `revoked-session-*` folders) | drwx------ / -rw------- | — not read by current code (`binding.py:56-57` names only `private/whatsapp`) — inferred |
| `runtime/connectors/whatsapp-personal/97a05c28…/whatsapp-personal` | -rwx------ | 27,316,080 |
| `run/wa/read.sock`, `run/wa/send.sock` | srw------- | 0 |
| `logs/whatsapp/receiver.log` | -rw------- | 13,049 |
| `operations/agentic/plugins/imported-whatsapp/` (`agentic.yaml` 33,594; `native/qorqut_whatsapp/guidance.md` 1,271; `index.json` 221) | -rw-r--r-- | |
| `config/extensions.json` entry `qorqut_whatsapp.extension:create`, config `{}` | | |
| `private/whatsapp-setup.json` | absent (setup finished) | |

Live rows (counts only): `signoffs` with `operation_name='whatsapp_send'`: 159; `jobs` with `kind='whatsapp.send'`: 82.

## 6. Agent text

| Text | Path | Tokens | Who gets it, how |
| --- | --- | --- | --- |
| Guidance | `R/qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/whatsapp/qorqut_whatsapp/guidance.md` | 318 | Ordubashy's start context through `native_connections` guidance (`extension.py:52-53`; `app/qorqut/agents/resolver.py:690-697`) |
| Orientation when not linked | `extension.py:56-57` | 21 | Same path |
| `whatsapp_setup` description | `setup.py:468-473` | 122 | Tool description |
| `whatsapp_setup` result `next` (ASK_OWNER) | `setup.py:57-60` | 94 | Tool result |
| Linked notice | `setup.py:61-63` | 74 | First message of the restarted Ordubashy session |
| `whatsapp_send` descriptions | `R/qorqut-agentic/.../tool-instructions/messages.json` ids `operations-propose-sending-one-plain-text-message-from-the` (673 chars ≈168), `operations-exact-chat-id-from-whatsapp-read-never-a` (55); index `tool-instructions/index.json:846-856` | ~185 | Tool description |
| `whatsapp_read` description | Go helper (`native/api.go`) | not counted | MCP server |
| Qorqbot guide paragraph | `app/qorqut/bootstrap/qorqbot_guide.py:141-147` | ~206 | Skill `qorqut-qorqbot-guide` (Ordubashy) |
| Onboarding step | `R/qorqut-agentic/.../agentic-management/instructions/onboarding-connect-tools.md:50-52` | ~70 | Ordubashy's onboarding workflow |

Skill: none. Hooks and nudges: none of its own; the linked notice is written in the extension (`setup.py:61-63`).

## 7. Core entanglement (files outside `extensions/whatsapp/`)

| `path:line` | What it does |
| --- | --- |
| `app/qorqut/connectors.py:3,19-24,57-69,110` | Hand-written Connections entry and status read from `extension.setup` |
| `app/qorqut/extension_connections.py:4` | Notes the hand-written cards |
| `app/qorqut/signoffs/privacy.py:6-7` | `PRIVATE_SIGNOFF_OPERATIONS={"whatsapp_send"}`, `PRIVATE_JOB_KINDS={"whatsapp.send"}`; used `signoffs/ports.py:165-167`, `background/integration.py:11` |
| `app/qorqut/domains/crm/sources.py:45` | `SENSITIVE_SIGNOFF_OPERATIONS={"whatsapp_send"}` |
| `app/qorqut/operations_history/projections.py:25-37` | Excludes `whatsapp_send` Signoff discussion from history |
| `app/qorqut/domains/learnings/sources.py:146` | Excludes `whatsapp_send` from learning sources |
| `app/qorqut/agents/operational_delegation.py:31` | Lists `whatsapp_send` among operations |
| `app/qorqut/domains/owner_inputs.py:71` | Mentions WhatsApp in a search description |
| `app/qorqut/agentic/installation.py:36,107-109,239` | Package `imported-whatsapp`, source root, installed-distribution provenance |
| `app/qorqut/agentic/installed_sources.py:8`, `inventory.py:16,797,805,864,874,884`, `text.py:26,93`, `managed_witness.py:29`, `upgrade.py:253` | Agentic-layer source id `whatsapp` by hand |
| `app/qorqut/bootstrap/qorqbot_guide.py:126,141-147` | Guide text |
| `app/qorqut/background/README.md:66` | `whatsapp` queue |
| `tools/distribution/native_launch.py:792-796,820,823,854-893,1076` | Launcher selection/adoption |
| `tools/distribution/native_update.py:188-190` | Update keeps bundled factories |
| `tools/distribution/native_build.py:205-234` | Signed helper check in the build |
| `tools/distribution/native_extension.py:20` | Says no bundle installs WhatsApp |
| `tools/distribution/runtime_source.py:70-72,102-109` | Ships native source/tools; built package data |
| `tools/distribution/check_native.py:54,76-83,109-137`; `check_optional_extensions_probe.py:35-37` | Download checks |
| `tools/prepare-local.py:5-52,101-122,154-297,410,471,492-522` | `--with-whatsapp WHEEL` |
| `tools/ci/changes.py:25-27` | Built-in extension paths |
| `R/.github/workflows/release-checks.yml:31,62-74,139`; `macos-checks.yml:63-67,123-137,252` | Builds helper, rebuild-compare, source archive |
| `dashboard/js/connectors.js:1-17,37-40,45,73-75,108-113,300,328-354,417-418,475` | Card, QR, polling |
| `dashboard/js/settings.js:49` | Search words |
| `dashboard/js/signoffs.js:767` | "WhatsApp message text" label fallback |
| `R/qorqut-agentic/.../source-instructions/index.json:302-305`; `tool-instructions/index.json:846-856`, `messages.json` | Agent text kept outside the extension |
| `R/qorqut-agentic/.../onboarding-connect-tools.md:50-52` | Onboarding |

Tests: `app/tests/test_whatsapp_setup.py`; mentions in `app/tests/test_connectors.py`, `test_extension_setup.py`, `test_extension_contract.py`, `test_extension_names.py`, `test_extension_registry.py`, `test_extension_setups.py`, `test_native_update_check.py`, `test_on_demand_guidance.py`, `test_settings_tools.py`; `tools/distribution/tests/test_native_launch_whatsapp.py`; `extensions/whatsapp/native/chat_listed_test.go`; `dashboard/tests/connections-browser.test.js`, `connectors-model.test.js`, `extension-cards.test.js`. `client.py:62` names `tests/test_whatsapp_signoffs_fingerprint.py`, which does not exist in `app/tests` (read listing).

## 8. Packaging and delivery

| Item | Fact | Source |
| --- | --- | --- |
| How it arrives | Built into every download as a wheel, selected by the launcher, dormant | `extensions/whatsapp/README.md:3`; `native_launch.py:866-893` |
| Downloads | Linux x86-64; Windows through WSL2 (Linux payload); Mac Apple silicon | `README.md:3`; `docs/distribution/MACOS.md:52-55`; `WINDOWS.md:60-61` |
| Platform pieces | Helper per target `linux_x86_64`, `macosx_13_0_arm64`; no Linux arm64, no Mac Intel | `tools/build.py:25` |
| Without a helper | `binding.supported()` false → status `unsupported`; runtime without the wheel starts without WhatsApp | `binding.py:65-67`; `native_launch.py:854-863` |
| Signing | Mac helper signed in its own build | `native_build.py:205-207`; `macos-checks.yml:123-124` |
| Third-party | Go modules (whatsmeow, go-sqlite3, …) compiled in; notices under `qorqut_whatsapp/third_party/` | `pyproject.toml:19`; `runtime_source.py:105-109` |
| Licences | `Apache-2.0 AND GPL-3.0-only`; `LICENSE`, `LICENSE-SCOPE.md`, `LICENSES/GPL-3.0.txt`, `SOURCE-AVAILABILITY.md`; corresponding-source archive built and published as a release artifact | `pyproject.toml:7-8`; `release-checks.yml:62-74,139` |
| Live (this server) | Release `dev-555eb46` has `venv/.../qorqut_whatsapp/bin/`; helper copied to `L/runtime/connectors/...` | read |

## 9. What does not fit the contract as it stands

| # | Need | Contract / code | Evidence | Kind |
| --- | --- | --- | --- | --- |
| W1 | `whatsapp_read` from an MCP server of its own attached to Ordubashy | Rule 2: no tool server of its own | `EXTENSION-CONTRACT.md:365-366`; `extension.py:84-86` | Forbidden |
| W2 | `whatsapp_setup` tool | Rule 5: no tool for setting up itself; `extensions_setup` instead | `EXTENSION-CONTRACT.md:370-371`; `setup.py:464` | Forbidden |
| W3 | Policy rule (Ordubashy-only, Global-only, signoff) | `policy_rules` not taken | `extension_registry.py:179` | Not built |
| W4 | Private Signoff visibility; core lists `whatsapp_send` as private/sensitive by hand | `private_signoffs` not taken | `extension.py:76-82`; `signoffs/privacy.py:6-7` | Not built |
| W5 | Own Signoff card (JS/CSS) | Allowed in principle (rule 13: "how its approval card looks"); `assets` not taken | `EXTENSION-CONTRACT.md:411-412`; `extension_registry.py:179` | Allowed, not built |
| W6 | `global_discovery_operations` | not taken | `extension.py:73-74` | Not built |
| W7 | Owner routes for set-up and QR | Contract: Qorqbot supplies routes and card; `owner_routes` not taken | `EXTENSION-CONTRACT.md:375-376`; `routes.py:232-256` | Replaced by contract parts, `pairing` card not built |
| W8 | `pairing` card | Card says not available | `dashboard/js/extension-cards.js:17,57` | Not built |
| W9 | Background program `whatsapp.send` and queue registered in `install` | Contract silent on background programs; passes through `_InstallView` unchecked | `extension.py:26-33,93`; `extension_registry.py:412-422` | Not covered (inferred) |
| W10 | Set-up writes a grant on Ordubashy's profile and restarts his session | Contract: switching on gives tools; grants are not mentioned | `setup.py:414-459`; contract §3 | Not covered |
| W11 | Helper binary per architecture inside the package | `platforms` names OS only; rule 14 is about wheels in a bundle; how the app build takes built-in extensions is undecided | `EXTENSION-CONTRACT.md:193,414-422,647` | Not decided / not built |
| W12 | Files outside `private/extensions/whatsapp/` (`config/`, `private/whatsapp*`, `runtime/connectors/`, `run/wa/`, `logs/whatsapp/`) | Rule 10: keys and data under `private/extensions/<id>/` | `binding.py:31-62`; `receiver.py:44-48` | Forbidden as is |
| W13 | Socket paths ≤104/108 bytes; moving sockets under `private/extensions/whatsapp/` lengthens them | Contract silent | `binding.py:70-76` | Not covered |
| W14 | States `linking`, `finishing`, `connected` + `send_ready`, `failed` | Contract statuses `setting_up`, `ready`, `needs_attention` | `setup.py:44`; contract §3 | Mapping needed |
| W15 | Service runs whenever linked, not gated on "on for an agent" | Rule 9 + `GatedService` | `receiver.py:37-39`; `extension_setup.py:232` | Built for contract extensions |
| W16 | Start-context guidance outside a skill | §7: text only via skills or `hooks.yaml` entries; every tool covered by a skill | `EXTENSION-CONTRACT.md:219-229`; `extension.py:52-57` | Forbidden as is |
| W17 | No disconnect / unlink | Rule 6 requires `disconnect` | `routes.py:222`; `EXTENSION-CONTRACT.md:375` | Not built in the extension |
| W18 | Package directly in folder; Go source in `native/`, build tool in `tools/` | §5: everything that runs under `code/` | listing; `EXTENSION-CONTRACT.md:147` | Forbidden as is |

## 10. What an existing installation must carry over

| What | From (`L/`) | To under the contract | Breaks if not carried |
| --- | --- | --- | --- |
| Binding (agent id, helper sha, sockets, account ref) | `config/whatsapp-personal.json` | `private/extensions/whatsapp/` (inferred) | Reader not prepared; send refused (account ref check `client.py:241`) |
| Send secret | `private/whatsapp-personal-send.key` | `private/extensions/whatsapp/` | Managed send fails until re-setup |
| Linked-device session | `private/whatsapp/session.sqlite3` (+wal/shm) | `private/extensions/whatsapp/` | Phone must be linked again |
| Message index | `private/whatsapp/messages.sqlite3` (+wal/shm) | same | History read by `whatsapp_read` lost |
| Helper copy | `runtime/connectors/whatsapp-personal/<sha40>/` | wherever the contract keeps the helper (not decided) | Binding check fails (`binding.py:123-129,174-180`) |
| Sockets | `run/wa/` | recreated at start | — (made at start) |
| Log | `logs/whatsapp/receiver.log` | optional | nothing |
| Old hand set-up folder | `private/whatsapp-personal/` | owner's choice | nothing in code reads it (inferred) |
| Ordubashy grant `whatsapp_send: signoff` | agent profile | contract switch / tool policy | Sends denied |
| System worker of `whatsapp.send` | jobs worker rows | same | Send jobs not run |
| Signoffs (159) and jobs (82) | core tables | stay | History and pending sends |
| Agentic package | `operations/agentic/plugins/imported-whatsapp/` | `plugins/whatsapp/` | Guidance missing; two copies if both kept |
| Selection entry | `config/extensions.json` | removed | A contract folder with id `whatsapp` is refused while selected (`extension_registry.py:150-151`) |

---

# Telegram

## 1. Identity

| Item | Fact | Source |
| --- | --- | --- |
| Id | `telegram` | read `extensions/telegram/qorqut_telegram/extension.py:17` |
| Folder | `extensions/telegram/` (package directly in folder, `tests/` inside, no `extension.yaml`) | read |
| Package / distribution | `qorqut_telegram` / `qorqut-telegram` 0.1.0; depends `qorqut-core==1.3.0.dev0`, `Pillow>=11,<13` | read `pyproject.toml:6-12` |
| Factory | `qorqut_telegram.extension:create`, config must be `None` or `{}` | read `extension.py:83-86` |
| Id rule | Passes | inferred |
| Tools | 7, all `telegram_` (§3) | read `catalog.py:3-11` |
| Tables | 9, all `telegram_`: `telegram_state, telegram_updates, telegram_messages, telegram_outbox, telegram_events, telegram_signoff_posts, telegram_owner_inputs, telegram_cleanup_jobs, telegram_file_payloads`; indexes/triggers `telegram_…` | read `schema.py:27-322`; `media_schema.py:26,45-165` |
| Core object with the name | `overseer_telegram_associations` (core table; does not start with `telegram_`, no clash with rule (a)) | read `app/qorqut/overseer/schema.py:12,61-65` |
| Clash | None with `<id>_` rules | inferred |

## 2. Code part: what it declares

| Part | Where | Accepted (`dev` and `J`) |
| --- | --- | --- |
| `storage()` — `storage_contribution()` + media storage (core-composed, part of schema fingerprint) | `extension.py:23-24` | **Refused**: `storage()` stays refused (`extension_registry.py:159,317-318`; contract rule 11) |
| `catalog()` — 7 entries | `extension.py:26-27` | Yes |
| `history()` — 9 tables `PRIVATE_EXCLUDED` | `extension.py:29-30`; `history.py:3-13` | No |
| `policy_rules()` — 4 agent tools Ordubashy role only + override/default; `telegram_notify` workers only | `extension.py:32-33`; `policy.py:1-15` | No |
| `operation_guidance()` — `telegram-replies.md` into start context when `telegram_send` is available | `extension.py:35-37`; `app/qorqut/agents/resolver.py:831-834` | No |
| `owner_input_sources()` — `telegram` evidence source | `extension.py:39-41` | No |
| `owner_notifications()` — owner reminder delivery to the `urgent` topic | `extension.py:43-44`; `notifications.py:13-29` | No |
| `reply_notifications(uow)` — last 30 outbound replies for the attention queue | `extension.py:46-48`; `reply_notifications.py:3-11` | No |
| `install(runtime)` — bridge (config `config/telegram.json`, state `extensions/telegram/`), operations, two admit hooks into reminders | `extension.py:50-59` | `install` yes |
| `services()` — service `telegram`, before `broadcast_dispatcher`, timeout 35 s | `extension.py:61-64` | Yes (gated) |
| `owner_routes()` — `POST /api/root/extensions/telegram/{telegram_status, telegram_delivery_get, telegram_delivery_resolve, telegram_notify}` | `extension.py:66-80` | No |
| Local program gateway — Unix socket, peer UID + per-producer secret, `notify`/`status` | `gateway.py:1-8,135-190`; `bridge.py:514-525` | Not a contract part |
| Command line `python -m qorqut_telegram validate|example|enroll|notify|status|resolve|composer-check` | `__main__.py:1-13,176-207` | Not a contract part |
| Signoffs in Telegram (post, reactions, replies → `SignoffService.review/respond`) | `signoffs.py:1-9` | Not a declaration part; runs in the bridge |
| Owner input into native sessions (arbiter, wakes/turns on Ordubashy) | `owner_input.py:1-16` | Not a declaration part; uses core `TYPE_TELEGRAM` |

## 3. Tools

| Tool | Exposure | Held for approval | Who has it today |
| --- | --- | --- | --- |
| `telegram_send` | mcp | No (`operations.py:29`, `supports_signoff=False`) | Role `ordubashy` + override; live Ordubashy `allow` |
| `telegram_send_file` | mcp | No | same |
| `telegram_history` | mcp | No (read) | same |
| `telegram_delivery_get` | mcp, dashboard | No (read) | same |
| `telegram_notify` | dashboard, worker | No | Registered workers only (`policy.py:12-14`); denied for agents (live Ordubashy settings deny) |
| `telegram_status` | dashboard | No (read) | Owner |
| `telegram_delivery_resolve` | dashboard | No | Owner |

Source `catalog.py:3-11`; `operations.py:75-92`. Mechanism: policy rule + explicit profile override; additionally the config binds the
Ordubashy chat to one exact agent id (`config.py:24-27`). Live: only agent `ordubashy` (role ordubashy, active) has overrides
`telegram_delivery_get, telegram_history, telegram_send, telegram_send_file: allow` (read `L/operations/agents/ordubashy/agent.yaml:42-45`
and `agent_profiles` row); none of the other 15 profiles has any. Its skill is **not** in Ordubashy's live skills
(`L/operations/agents/ordubashy/.claude/skills/` listing). No default role selects it (only `index.json:295-296` and the skill file name it).

## 4. Set-up today

| Step | Fact | Source |
| --- | --- | --- |
| By hand, outside Qorqbot | Bot from Telegram; private forum supergroup with three topics (Ordubashy, Signoffs, Urgent); bot made admin with delete right | `docs/TELEGRAM-OWNER-BRIDGE.md:10-33,71-77,454-466` |
| Config file | `instance/config/telegram.json` (0600): `version, enabled, activation_at, bot_token_file, expected_bot_id, expected_installation_id, expected_owner_principal_id, owner_telegram_user_id, dashboard_origin, chats{ordubashy{agent_id,chat_id,message_thread_id,type}, signoffs{…}, urgent{…}}, program_gateway{enabled, socket_path, producers[{producer_id, secret_sha256, peer_uid, enabled}]}` | key names read from `L/config/telegram.json`; `config.py:1-30` |
| Token | Separate 0600 file named by `bot_token_file` | `docs/TELEGRAM-OWNER-BRIDGE.md:38,47` |
| Terminal commands | `validate`, `example`, `enroll` (producer secret file), then set `enabled: true` and restart | `__main__.py:1-13,56-70`; `TELEGRAM-OWNER-BRIDGE.md:417-422,454-466` |
| Pins | installation id and owner principal id found by hand and pinned; a mismatch closes every effect | `TELEGRAM-OWNER-BRIDGE.md:125-134`; `bridge.py:38` |
| Env | `QORQUT_TELEGRAM_CONFIG_FILE` (passed through by launcher `native_launch.py:118`); `extension.py:56` passes the config path explicitly; state dir default `$XDG_STATE_HOME/qorqut/telegram` overridden to `instance/extensions/telegram` | `config.py:23`; `bridge.py:44-49`; `extension.py:56` |
| Card | None (not in `connectors.py:19-23`); no dashboard page calls `telegram_status` (grep of `dashboard/js`) | read |
| Ordubashy's part | "cannot be added from a conversation. Record the request as open." | `onboarding-connect-tools.md:53-54` |
| Contract kind | None fits whole: bot token is a `key` field; chat/topic ids, owner Telegram user id need discovery from the bot's updates; pins come from the database; gateway producers are a second kind of secret | inferred from the config keys above |
| Kinds built | `key` built (`extension_setup.py:35-110`); `sign-in`/`pairing` not (card) | read |

### What a set-up kind needs to carry Telegram (facts from today's config and docs)

| Need | Today |
| --- | --- |
| A secret (bot token) checked against Telegram (`getMe` → `expected_bot_id`) | `TELEGRAM-OWNER-BRIDGE.md:47`; contract rule 6 `accept` |
| Discovery of chat id, three topic ids, owner's Telegram user id (only learnable from updates the bot receives) | config keys; `TELEGRAM-OWNER-BRIDGE.md:71-80` ("startup cannot prove that a topic exists") |
| Pins not typed by the owner (`expected_installation_id`, `expected_owner_principal_id`) | `TELEGRAM-OWNER-BRIDGE.md:125-134` |
| `activation_at` cut-off; messages before it ignored | `TELEGRAM-OWNER-BRIDGE.md:55` |
| Producer enrolment for the gateway (secret file, sha256, peer uid) | `__main__.py:56-70` |
| Re-linking: token rotation keeps cursor and `activation_at` | `TELEGRAM-OWNER-BRIDGE.md:414-423` |
| Restart after enabling | `TELEGRAM-OWNER-BRIDGE.md:464` |
| One poller per installation and bot (OS lock); 409 conflict backs off 30 s | `bridge.py:66-88`; `poller.py:74-78` |

## 5. Data and processes

| Item | Fact | Source |
| --- | --- | --- |
| Threads in the service | long-poller (`getUpdates`), control thread, spool watch, gateway socket server | `bridge.py:326-365,514-525`; `TELEGRAM-OWNER-BRIDGE.md:29-31` |
| Lock | `poller-<key>.lock` with `flock LOCK_EX|LOCK_NB`; held | `bridge.py:66-88`; live pid 4026209 holds `~/qorqut-v1.2/extensions/telegram/poller-a727eafcf6fcbcb2.lock` (`/proc` fd 26) |
| Outside programs | None; Pillow for image checks | `pyproject.toml:12` |
| Kept running | Inside the service; Linux; Mac gateway broken (`SO_PEERCRED`) until PR 315; Windows via WSL | `gateway.py:135-137`; PR 315 body |
| Tables | 9 `telegram_*`, defined in the extension, composed into the core store by `storage()`; foreign keys to core `principals(id)` and `signoffs(id)` (`schema.py:31,95,152,157,202,244,245,249`; `media_schema.py:48`); trigger uses `json_each` (`media_schema.py:152`) | read |

Live tables (`mode=ro`, counts): `telegram_state` 1, `telegram_updates` 309, `telegram_messages` 2,441, `telegram_outbox` 2,209,
`telegram_events` 2, `telegram_signoff_posts` 1,433, `telegram_owner_inputs` 279, `telegram_cleanup_jobs` 1,445,
`telegram_file_payloads` 23; core `overseer_telegram_associations` 0. Core rows marked Telegram: `native_inputs.input_type='telegram'` 261,
`native_owner_turns.via='telegram'` 128, `global_chat_messages.origin='telegram'` 15, `global_chat_turns.origin='telegram'` 7,
`reminder_occurrences` receipt kind `telegram` 32 (inbox 389). Latest `telegram_messages` row 2026-11-29T00:01Z (in use today).
`extensions` and `extension_deliveries` tables: 0 rows.

Live files:

| Path | Mode | Size | Notes |
| --- | --- | --- | --- |
| `L/config/telegram.json` | -rw------- | 1,409 | `enabled` true, gateway enabled, 2 producers enabled |
| `L/extensions/telegram/` | drwx------ | | written by the bridge: `require_private_directory(wall_state_dir())` `bridge.py:489`, lock `bridge.py:493-494`, spool `:488`, media `media_payloads.py:5,62,779-790` |
| `L/extensions/telegram/poller-a727eafcf6fcbcb2.lock` | -rw------- | 0 | held by the live service |
| `L/extensions/telegram/spool/` | drwx------ | empty | |
| `L/extensions/telegram/outbound-media/` | drwx------ | empty (mtime 2026-11-27) | |
| `~/.config/qorqut/telegram/` | drwx------ | `bot-token-20260930` 47, `bot-token-20260930-r2` 47, `config.json` 1,856, `local-programs.secret` 44 (all -rw-------) | outside the instance; `bot_token_file` points into this folder |
| `~/.local/state/qorqut/telegram/` | drwx------ | `notify.sock` (srw-------, listening), older `poller-…lock` (2026-09-30), empty `spool/`, `outbound-media/` | outside the instance; `program_gateway.socket_path` points here |
| `L/operations/agentic/plugins/imported-telegram/` | -rw-r--r-- | `agentic.yaml` 33,658; `native/qorqut_telegram/resources/telegram-replies.md` 242; `index.json` 258 | |
| `L/config/extensions.json` | | entry `qorqut_telegram.extension:create`, config `{}` | |

### `extensions/telegram` and a contract extension with id `telegram`

| Case | What happens | Source |
| --- | --- | --- |
| Discovery today | `L/extensions/telegram` has no `extension.yaml`, so it is not seen | `extension_registry.py:134-135` |
| `delivery: downloadable`, installed by the contract | The change is an **update** because the folder exists | `bootstrap/extension_change.py:262` |
| At the restart | The folder (lock, spool, outbound media) is moved to `L/extension-backups/<change id>/telegram` and the bundle folder moved in | `extension_change.py:293-305,333-337` |
| Then | Today's bridge, if still selected, writes its state into the new extension folder (`extension.py:56`); and the contract folder is refused while `qorqut_telegram` is still selected | inferred; `extension_registry.py:150-151` |
| Removal later | Folder moved to backup; private state inside it goes too | `extension_change.py:293-305` |
| `delivery: built-in` | Folder in the app's `qorqut-code/extensions/telegram/`; `L/extensions/telegram` ignored, but a built-in found there would be refused ("wrong place for its delivery") only if it held an `extension.yaml` | `extension_registry.py:57-59,147-149` |

## 6. Agent text

| Text | Path (`R/qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/`) | Tokens | Who gets it |
| --- | --- | --- | --- |
| Replies guidance | `source-instructions/telegram/qorqut_telegram/resources/telegram-replies.md` | 61 | Start context of an agent with `telegram_send` available (`resolver.py:831-834`) — live: Ordubashy |
| Skill `qorqut-role-telegram-owner-communication` (`read_for: Talking to the owner in Telegram, or sending a file there`, no tool names in backticks) | `…/optional/roles/skills/telegram-owner-communication/SKILL.md` | 4,407 | Nobody by default; not in live Ordubashy |
| Connector role notes | `…/optional/roles/CONNECTOR.md` | 553 | Not delivered (historical, `R/qorqut-agentic/docs/RUNTIME-INSTRUCTIONS.md:25`) |
| Brief section | `…/optional/roles/BRIEF-SECTION.md` | 85 | Same |
| Tool descriptions | `tool-instructions/messages.json` (7 strings naming Telegram, 3,302 chars ≈ 826), `index.json:731-841` keyed to `extensions/telegram/...` sources | ~826 | Tool descriptions |
| Onboarding line | `agentic-management/instructions/onboarding-connect-tools.md:53-54` | ~25 | Ordubashy onboarding |
| Owner-input skill line | `imported-role-skills/native/skills/owner-input/SKILL.md:115` | ~12 | Agents with that skill |
| Notices in Telegram topics (queue feedback, Signoff status) | written in the extension (`owner_input.py`, `signoffs.py`) | not counted | Owner |

Hooks and nudges: none of its own; the start-context text arrives through `operation_guidance` (core `resolver.py`).

## 7. Core entanglement (outside `extensions/telegram/`) — what has to be cut if Telegram leaves the core

**A. Core calls into Telegram through generic hooks where Telegram is the only implementer**

| `path:line` | What it does |
| --- | --- |
| `app/qorqut/reminders/delivery.py:169-174` | Owner reminder delivery: first extension with `owner_notifications()` (only Telegram) publishes to the `urgent` topic |
| `app/qorqut/reminders/service.py:313-316` | Marks owner reminders `owner_transport_not_installed` when no such extension |
| `app/qorqut/reminders/service.py:730-731` | Accepts receipt kinds `inbox` + extension ids with `owner_notifications` |
| `app/qorqut/reply_notifications.py:120`; `attention_queue.py:14`; `transport/http.py:409` | Attention queue reads `reply_notifications(uow)` (Telegram replies) |
| `app/qorqut/native_chat/delivery_reconciliation.py:29,82`; `overseer/operations.py:286`; `overseer/access.py:176`; `overseer/evidence.py:2127`; `overseer/external_sources.py:7,15` | `owner_input_sources` (Telegram evidence source) |
| `app/qorqut/agents/resolver.py:831-834`; `composition/catalog.py:179` | `operation_guidance` into start context |
| `app/qorqut/extensions.py:550` | Collects `policy_rules, private_signoffs, signoff_outcomes, operation_guidance, owner_input_sources` |

**B. Core names Telegram by hand**

| `path:line` | What it does |
| --- | --- |
| `app/qorqut/native_chat/contracts.py:4,53,57,66,135` | `TYPE_TELEGRAM` input type, owner origin |
| `app/qorqut/native_chat/arbiter.py:3,22-26,51,65-68,327` | Telegram input wakes an asleep agent and turns an off agent on (`TURNS_ON`) |
| `app/qorqut/native_chat/opener.py:9,20,52,66` | `OWNER_SOURCES={"chat","telegram"}` |
| `app/qorqut/native_chat/store.py:278,461` | Telegram uncertain input counted as submitted |
| `app/qorqut/native_chat/schema.py:94,267` | CHECK constraints `input_type`/`via` include `telegram` |
| `app/qorqut/composition/schema_ddl.py:609,630` | CHECK `origin` includes `telegram` (`global_chat_messages`, `global_chat_turns`) |
| `app/qorqut/overseer/schema.py:12,61-65`; `overseer/retention.py:120`; `overseer/retention_drain.py:95` | Core table `overseer_telegram_associations` |
| `app/qorqut/native_chat/adapters.py:55,176`; `native_chat/chat.py:134,843,847`; `transport/agent_terminal_control.py:541`; `management/identity.py:45` | Comments/docstrings naming Telegram |
| `app/qorqut/transport/terminal_composer.py:12` | Points to `python -m qorqut_telegram composer-check` |
| `app/qorqut/reminders/__init__.py:3`; `reminders/views.py:34` | Retired Telegram-backed reminder tool shape |
| `app/qorqut/domains/owner_inputs.py:87` | `via` values include `telegram` |
| `R/qorqut-code/qorqut-operations/qorqut_operations/storage/quiescence.py:197,213,224` | Reserved recovery writer slot `telegram` |
| `…/qorqut_operations/signoffs/notifications.py:162`; `policy/rules.py:15` | Comments |
| `app/qorqut/agentic/installation.py:35,107-109,239`; `installed_sources.py:8`; `inventory.py:16,796-805,864,874,884`; `text.py:25,93`; `managed_witness.py:29`; `upgrade.py:253` | Agentic source/package `telegram` by hand |
| `app/service-constraints.txt:17` | Comment for Telegram photo validation (no pin follows) |
| `tools/distribution/native_extension.py:21`; `check_optional_extensions.py:35-36`; `native_launch.py:118`; `runtime_source.py:42,50,74,112-116`; `check_native.py:95`; `RUNTIME-CONTENTS.md:39-41` | Bundle install, exclusion from default download |
| `tools/ci/changes.py:24,82-83`; `R/.github/workflows/release-checks.yml:21,87-93` | CI and bundle build with Pillow 12.3.0 |
| `dashboard/js/chat-view.js:571,881,1139,1301`; `css/chat-view.css:212-220`; `js/global-chat.js:115,274-275,437-438`; `js/attention-queue.js:140,514`; `js/owner-timeline.js:59` | Telegram input collapsed/labelled in Chat, `telegram_send` counted as a message, "on Telegram" |
| `R/qorqut-agentic/.../onboarding-connect-tools.md:53`; `owner-input/SKILL.md:115`; `tool-instructions/*` | Agent text |
| `<add-on sources>/extensions/qorqut-content/qorqut_content/extension.py:113-116` | Content service ordered `start_before="telegram"` |
| `R/services/email-engine/tools/outlook_watchdog/README.md:24-80` | Email engine watchdog posts urgent notices through the gateway socket |

"Urgent notices": core has no call to `telegram_notify` (grep of `app/qorqut`); urgent notices come from the gateway, the CLI and
`telegram_notify` workers, and Signoff urgency is read by the bridge from `SignoffNotifications` (`signoffs.py:3-4`).
Core reaches Telegram's code only through the hooks in A; Telegram reaches into ~34 core modules (count of distinct `from qorqut…`
imports in `qorqut_telegram`), e.g. `qorqut.signoffs.execution`, `qorqut.reminders.legacy`, `qorqut.native_chat`, `qorqut.overseer.access`.

Tests: `extensions/telegram/tests/` (7 files; not in CI per PR 315 body); in `app/tests/`: `test_extension_bundle.py`,
`test_extension_names.py`, `test_managed_wake.py`, `test_managed_end_to_end.py`, `test_managed_session_binding.py`,
`test_managed_adapter.py`, `test_chat_terminals_mode.py`, `test_owner_turn_index.py`, `test_terminal_adapter.py`,
`test_first_conversation.py`, `test_extension_contract.py`, `test_extension_registry.py`; dashboard `chat-input-recall.test.js`,
`owner-timeline.test.js`.

### Open pull request 315 (`fix/mac-connectors`, OPEN, base `dev`), Telegram part

1. `gateway.peer_uid` no longer uses `socket.SO_PEERCRED` (absent on macOS, raised `internal_error`); it calls a new core helper `qorqut/unix_peer.py` (Linux `SO_PEERCRED`, macOS `LOCAL_PEERCRED`, else `None`).
2. `authenticate` refuses when the uid is `None` instead of catching `OSError`; adds `extensions/telegram/tests/test_gateway_peer.py` (83 lines).
3. Adds a new core module the Telegram extension imports (`unix_peer`); the body says it should switch to #313's `qorqut_system.channel_unix.peer` if that lands first.

## 8. Packaging and delivery

| Item | Fact | Source |
| --- | --- | --- |
| How it arrives | Separate bundle `telegram.tar.gz` (Telegram wheel + Pillow wheel) installed from a terminal while stopped: `./qorqbot extension-install <bundle> --sha256 …` | `docs/distribution/README.md:118-128`; `native_extension.py:1-21`; `release-checks.yml:87-93` |
| Default download | Excluded (`runtime_source.py:74,112-116`); `check_native.py:95` asserts no `telegram_` tables | read |
| Platforms | Linux; Windows via the same Linux bundle; Mac needs a Mac Pillow bundle | `WINDOWS.md:60-62`; `MACOS.md:55-56` |
| Update | App update refused for installs with this bundle-installed extension | contract §13 line 534; `native_update.py:188-190` |
| Third-party | Pillow (12.3.0 in the release workflow) | `release-checks.yml:89` |
| Licence | `PolyForm-Noncommercial-1.0.0`; `LICENSE`, `LICENSES/Apache-2.0.txt`, `RELEASE-LICENSES.json` | `pyproject.toml:7-8` |
| Live | Installed in release venv `dev-555eb46/venv/.../qorqut_telegram` | read |

## 9. What does not fit the contract as it stands

| # | Need | Contract / code | Evidence | Kind |
| --- | --- | --- | --- | --- |
| T1 | `storage()` composed into the core store | Only `tables()`; `storage()` refused | `extension_registry.py:159,317-318`; `extension.py:23-24` | Forbidden |
| T2 | Foreign keys to `principals`, `signoffs` | Rule 11: FKs only to own tables | `EXTENSION-CONTRACT.md:389-393`; `composition/extension_tables.py:162-166`; `schema.py:31,…,249` | Forbidden |
| T3 | Trigger using `json_each` | Rule 11 refuses table-valued functions | `media_schema.py:152`; `EXTENSION-CONTRACT.md:392-393` | Forbidden |
| T4 | Tables already exist on live, made by `storage()`; `tables()` only creates new tables and refuses a taken name | `bootstrap/agentic_migration.py:750-762` | read; outcome inferred | Not built (no adoption of existing tables) |
| T5 | `history`, `policy_rules`, `operation_guidance`, `owner_input_sources`, `owner_notifications`, `reply_notifications`, `owner_routes` | Not taken | `extension_registry.py:179` | Not built |
| T6 | Sends to the owner's Telegram without a Signoff | Rule 3: held for approval by default | `operations.py:29`; `EXTENSION-CONTRACT.md:367` | Allowed only if not the default (owner question) |
| T7 | `telegram_notify` for workers and the gateway | Contract knows agents' tools only | `catalog.py:8`; `policy.py:12-14` | Not covered |
| T8 | Local socket gateway with peer UID | Not covered; macOS fix pending (PR 315) | `gateway.py:1-8` | Not covered |
| T9 | Owner input as an input type in core schema and arbiter (`telegram`) | Contract has no "owner channel" part | §7 B | Not covered |
| T10 | Config in `config/`, token and gateway socket outside the instance, state in `<instance>/extensions/telegram` | Rule 10: `private/extensions/<id>/` | §5 | Forbidden as is |
| T11 | State folder at `<instance>/extensions/telegram` = the contract's downloaded-extension folder | Install moves it to backup | `extension_change.py:262,293-337` | Conflict |
| T12 | Set-up: token + discovery + pins + producers + restart | Kinds `key` (built), `sign-in`/`pairing` (not built) | §4 | Not built |
| T13 | Skill name `qorqut-role-…`, `read_for` without tool names | §7: `qorqut-plugin-<skill id>`, tools in backticks; every tool covered | `SKILL.md:2-4`; `EXTENSION-CONTRACT.md:219-224` | Forbidden as is |
| T14 | Start-context text outside skill/hooks | §7 | `extension.py:35-37` | Forbidden as is |
| T15 | Agents' tools need explicit per-profile grants | Contract: on/off per agent gives the tools | `policy.py:5-11`; contract §3 | Mapping needed |
| T16 | Package directly in folder, `tests/` inside | §5 | listing | Forbidden as is |
| T17 | Service ordering named by others (`start_before="telegram"` in content add-on) | Contract silent | private add-on `extension.py:116` | Not covered |

## 10. What an existing installation must carry over

| What | From | To under the contract | Breaks if not carried |
| --- | --- | --- | --- |
| Config (pins, chats, topics, owner id, gateway producers) | `L/config/telegram.json` | `private/extensions/telegram/` | Bridge disabled |
| Bot token | `~/.config/qorqut/telegram/bot-token-*` | `private/extensions/telegram/` | No polling or sending |
| Producer secret(s) | same folder (`local-programs.secret`) and producers' own files | stays with producers; sha256 in config | Gateway callers refused |
| Gateway socket path | `~/.local/state/qorqut/telegram/notify.sock` | new path → producers' configs change (email engine watchdog README:72-80) | Urgent notices from local programs fail |
| Poller lock, spool, outbound media | `L/extensions/telegram/` | `private/extensions/telegram/` | Lock re-made; pending spool/media lost if not empty (both empty today) |
| 9 tables and rows (§5 counts) | core store | stay; must be recorded as the extension's tables | Cursor (`telegram_state.poll_offset`), outbox, Signoff posts, uncertain sends lost or duplicated |
| Core rows typed `telegram` (inputs 261, owner turns 128, chat 15/7, reminder receipts 32) | core tables with CHECK constraints | stay; CHECK constraints must keep `telegram` | Old rows violate a narrowed CHECK |
| Ordubashy overrides (4 tools) | agent profile | contract switch | Tools denied |
| Agentic package | `L/operations/agentic/plugins/imported-telegram/` | `plugins/telegram/` | Guidance missing; two copies if both kept |
| Selection entry | `L/config/extensions.json` | removed | Contract folder refused while selected |
| Mac installs | — | — | Gateway unusable until PR 315 or #313 lands |

---

## Questions for the owner

1. Is WhatsApp `built-in` (as today) or `downloadable`?
2. Is Telegram a `built-in` or a `downloadable` extension once it is a separate plugin, or kept outside the public repository like Paper?
3. Should Telegram's owner messages stay an input type in the core schema and arbiter (`telegram` in CHECK constraints, `TURNS_ON`), or become a general "owner channel" that any extension can feed, or be removed from core with old rows kept?
4. Should owner reminders keep going to an extension transport (`owner_notifications`), go to the inbox only, or go to whatever "urgent notices" extension is on?
5. Is the Signoffs topic (deciding Signoffs by reaction/reply in Telegram) part of the Telegram extension's "mirror the urgent notifs" scope, or dropped?
6. Is the Ordubashy two-way topic (owner messages into his session, `telegram_send`) kept, or does Telegram become outbound-only?
7. Should `telegram_send`/`telegram_send_file` to the owner's own chat be held for approval (contract rule 3 default) or not held?
8. Should the local program gateway (email engine watchdog posting urgent notices) stay in the Telegram extension, move to core, or be dropped?
9. For WhatsApp's reader: may an extension attach its own tool server (contract change), or must `whatsapp_read` become a Qorqbot tool that talks to the helper?
10. Should `whatsapp_setup` be replaced by `extensions_setup`, or kept?
11. Should a `disconnect` (unlink the phone) be offered for WhatsApp, as contract rule 6 requires?
12. On live, should the old `private/whatsapp-personal/` folder (earlier set-up, pair images, revoked sessions) be kept, moved into the private part, or deleted?
13. Should the contract `platforms` field gain architectures (WhatsApp ships only Linux x86-64 and Mac arm64), or is "unsupported on this computer" from the extension enough?
14. Should the Telegram skill (4,407 tokens, today given to no agent) be shipped in the plugin part, shortened, or left out?

## Not checked

- `whatsapp_read` tool list and its description text inside the Go helper (`native/api.go`): not opened in detail.
- whatsmeow QR code lifetimes (how many codes, how long): library not opened; only the expiry detection was read.
- Which of the two bot token files `bot_token_file` names (not printed by rule).
- Which programs connect to the gateway today (two producers enabled; identities not printed).
- System worker rows for `whatsapp.send` (count not taken).
- Whether contract rule 3 ("held by default") is enforced by code for contract extensions.
- `J` branch: only `CONTRACT_PARTS`, the card's `sign-in`/`pairing` text and the contract diff were compared; its new `setup.guide` exists there (could carry `ASK_OWNER`), not checked against WhatsApp.
- Telegram behaviour on Mac/Windows beyond PR 315's body; PR #313 not opened.
- `L/.coordination/` Telegram files and `L/operations/agents/ordubashy/scratch/*telegram*`, `*whatsapp*` notes: names seen, not opened.
- Tests were not run.
