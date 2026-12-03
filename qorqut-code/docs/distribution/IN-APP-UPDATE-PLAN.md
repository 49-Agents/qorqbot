# In-app update: plan

Manager's plan for the ACLA run of 3 December 2026. Four Workers build four parts in parallel, each in its own
worktree. This file is the specification all four share. Each Worker also has its own handoff file with its steps.
Where this plan and the code disagree, or a decision is missing, stop that part and ask Manager with `ask-question`.

## 1. What the owner gets

1. The dashboard says "Qorqbot 1.8.0 is available" with an **Update** button (today: a link to the download page).
2. One click downloads the new version. The owner sees a progress bar, then "Checking the download".
3. When the download is checked: "Qorqbot 1.8.0 is ready to install" with a **Restart and update** button.
4. After that click the page shows a list of steps that tick off while Qorqbot is down: closing agent sessions,
   unpacking, switching, setting up, backing up, updating the database, updating agent instructions, updating agents,
   checking, starting. This takes one to five minutes.
5. Qorqbot starts again on the same address. The page reloads and says "Updated to 1.8.0", or "The update was not
   installed" with one plain reason, and then the old version is running unchanged.

## 2. Facts this plan rests on (all checked in the code at `origin/dev` 12e3ec39)

- The folder install is `<root>/qorqbot` (shell script), `<root>/runtime/` (program), `<root>/instance/` (the owner's
  data), `<root>/.run/` (locks and state). The launcher `runtime/launch.py` (source
  `qorqut-code/tools/distribution/native_launch.py`) holds `.run/app.lock`, runs the service as a child and starts it
  again when the child exits with code 75 (`run_service`, `RESTART`; the service side is
  `app/qorqut/service/restart.py` `request_restart`). The launcher sets `QORQUT_FOLDER_ROOT` for the service.
- `./qorqbot update ARCHIVE --sha256 HEX` runs `runtime/update.py` (source `tools/distribution/native_update.py`). It
  runs from the INSTALLED version, needs the app stopped (it takes `.run/app.lock` and
  `instance/operations/.runtime/instance-lifetime.lock`), replaces only `runtime/` and the `qorqbot` script, keeps the old
  runtime, journals to `.run/update.json` and restores the old runtime when setup or the admission check fails.
- Today it refuses every release that changes the database schema or the managed agent instructions. Every release
  from 1.3.1 to 1.7.0 did one or both, so today's updater has never been able to update a real installation. A
  one-click button on top of it would fail every time. So this plan has two halves: the click-to-restart flow, and
  teaching the updater to carry the database and the instructions across (called "carry" below).
- The product already has every tool for the carry; the developer's own server uses them by hand at each redeploy
  (`/home/alp/qorqbot-redeploy`, readable, never to be edited):
  - database steps: `app/qorqut/migration/upgrade.py` (`inspect`, `apply`; one transaction; recognises the store by its
    exact state; needs `InstanceOwnership`);
  - instructions: `app/qorqut/agentic/upgrade.py` `prepare_upgrade` (read-only plan) and `apply_upgrade` (journaled, can
    be resumed, has no rollback; conflicts only block);
  - role and plugin pins of agents: `app/qorqut/migration/package_adoption.py` (`inspect`, `apply`);
  - a coordinator of the same shape, with backup and journal, already runs from the launcher:
    `app/qorqut/bootstrap/extension_install.py`.
- The service refuses to start on a store or an instruction layer that does not match it; it never migrates at start.
- Release files are on GitHub with fixed names: tag `v<version>`, `qorqbot-<version>-<platform>.tar.gz` for
  `ubuntu24-x86_64` and `macos14-arm64`, and `SHA256SUMS` (lines `<hex>  <file name>`), under
  `https://github.com/49-Agents/qorqbot/releases/download/v<version>/`. Downloads redirect to
  `release-assets.githubusercontent.com`. Windows runs the Linux package inside WSL.
- The app already learns the latest version: `app/qorqut/account.py` `update_view` (from `GET /v1/releases/latest` of
  the account service, checked every 6 hours). The account service is not changed by this plan.
- The dashboard's patterns to reuse: download with a progress bar polled every 2 s (`dashboard/js/agent-clients.js`,
  `app/qorqut/agent_cli_install.py`), the owner-only route template in `app/qorqut/transport/http.py` (for example
  `/root/about`, `/root/agent-clients`), the notice in `dashboard/js/account-gate.js` `paintUpdate`, Settings > About in
  `dashboard/js/settings.js` `paintAbout`. The dashboard has no general "server is away" handling.
- The Mac app (`tools/distribution/macos_app/electron`) starts `./qorqbot --port N` as a child and watches that process;
  it offers its own update only when the version inside the app is newer than the installed one.

## 3. Decisions

D1. **Order of work.** Download and checks happen while Qorqbot runs. Everything that changes files happens after the
    owner clicks "Restart and update", while the service is down. The app cannot replace the program it runs from.

D2. **Who installs.** The launcher. When the service exits with the restart code and a valid request file is waiting, the
    launcher does not start the service again; it replaces itself (`os.execv`, same process id) with
    `<root>/qorqbot update --apply-request`. When the updater has finished or has put the old version back, it replaces
    itself with `<root>/qorqbot start --port <same port> --no-open`. One process id from start to end, so the Terminal
    window, the Mac app and a service manager all keep watching the same process.

D3. **Where the package comes from.** The app builds the two addresses itself from the version the account service
    reported: the archive and `SHA256SUMS` under the GitHub release address in section 2. It follows redirects only to
    `https` on `github.com` or a host ending in `.githubusercontent.com`. The archive's SHA-256 must be the one
    `SHA256SUMS` lists for that exact file name. No signature of our own in this run (see section 8). Trust is the same
    as for the manual download today: GitHub over HTTPS.

D4. **What the updater accepts now.** A new version with other database steps and other managed instructions is
    accepted when the new version itself says it can carry this installation (section 6). It is refused, and the old
    version put back, when: the store matches no state of the new version's upgrade chain; the instruction plan has a
    conflict other than the two the carry fixes itself (D6); a private folder is missing; role adoption reports a
    conflict; any step fails; the final checks fail. The old restrictions that stay: other platform, optional
    extensions outside the bundled set, agents running in terminals (Terminals mode), remaining helper processes.

D5. **Back-up and way back.** Before the first write to the instance, the updater copies everything the carry may change
    (the list comes from the new version) and checks the copy. On any failure it puts the copy back, then the old
    runtime. After the new version has started, there is no way back (as today).

D6. **Owner's own instruction edits.** Uncommitted edits in the instruction tree are committed first, as they are, with
    the message "Keep instruction edits made before the update to <version>". A non-empty write-ahead log of the
    instruction state store is checkpointed first. A file the owner edited AND the release changed is a conflict: the
    update is refused with the file names. No merge, no question to the owner in this run.

D7. **While Qorqbot is down** the updater answers on the same port with the progress, so the open dashboard page (and
    anyone who reloads) sees the steps instead of a connection error.

D8. **Where it is offered.** Only when the service was started by a launcher that can do D2 (the launcher sets
    `QORQBOT_IN_APP_UPDATE=1` for the service) and the folder has a released version. Elsewhere (a source checkout, a
    service manager without the launcher) the dashboard keeps today's download link.

D9. **Stop during an update.** A stop signal that arrives while the updater works is remembered, never acted on in the
    middle: the updater finishes or puts the old version back, then exits without starting the service.

D10. **Disk.** The download needs free space of at least 6 times the archive size and at least 2 GiB. The carry needs
     twice the size of what it backs up plus 512 MiB. Otherwise refused before anything changes, with the numbers.
     After a completed update `.updates/` keeps the two newest records; older ones are deleted. A downloaded archive of
     a version that is not newer than the installed one is deleted at service start.

D11. **Words.** Every sentence the owner reads is plain, short English. No internal names (carry, journal, payload,
     schema, binding) in owner-facing text. Never mention licensing in any text.

## 4. The sequence, end to end

```
service (running)                    launcher                      updater (old runtime's update.py)        new runtime
-----------------                    --------                      ---------------------------------        -----------
download archive + SHA256SUMS
verify, read PAYLOAD.json   -> "ready"
owner clicks Restart and update
write .run/update-request.json
request_restart() -> exit 75  --->   sees request, execv  --->     read request, move it aside
                                                                   write .run/app.json (same pid, same url)
                                                                   serve progress on the port
                                                                   stop: close agent sessions and browsers
                                                                   unpack, check package, platform, store
                                                                   switch: runtime -> .previous-runtime, new in
                                                                   setup: prepare + initialize  ---------> (new launch.py)
                                                                   carry plan  ---------------------------> native_update_carry plan
                                                                   if needed: back up, phase "carrying"
                                                                              carry apply  ---------------> database, instructions, agents, verify
                                                                   final gate ---------------------------> native_update_check
                                                                   replace the qorqbot script, phase "complete"
                                                                   (any failure: put data back, put runtime back)
                                                                   stop serving, remove app.json
                                     <---  execv  ./qorqbot start --port N --no-open
                                     new (or old) launcher starts the service
service: reads .run/update-progress.json -> "last" result for the dashboard
```

## 5. Contracts between the parts

Every file below is written with a temporary file and a rename, mode 0600, in a 0700 folder.

### C1. Capability
The launcher puts `QORQBOT_IN_APP_UPDATE=1` into the service child's environment (not into `environment()` used for
setup). The service offers the in-app update only when this is `1`, `QORQUT_FOLDER_ROOT` is set and
`<root>/runtime/PAYLOAD.json` has a `version` that `account._version_key` can read.

### C2. Request file `<root>/.run/update-request.json` (service writes; launcher and updater read)
```json
{"format": 1, "version": "1.8.0", "archive": "/abs/root/.updates/downloads/qorqbot-1.8.0-ubuntu24-x86_64.tar.gz",
 "sha256": "<64 lowercase hex>", "port": 1049}
```
Valid only when: exactly these keys; `format` is 1; `version` matches `\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?`; `archive`,
resolved, is a regular file (not a link) directly inside `<root>/.updates/downloads/`; `sha256` is 64 lowercase hex;
`port` is an integer from 1024 to 65535. The launcher and the updater each validate it. An invalid file is renamed to
`update-request.refused-<hex>.json` and the service is started again as on a plain restart. The updater moves a valid
request to `.run/update-request.taken.json` before anything else, so it is applied at most once.

### C3. Progress file `<root>/.run/update-progress.json` (updater writes; status server and service read)
```json
{"format": 1, "from": "1.7.0", "version": "1.8.0", "state": "running", "message": null,
 "started_at": "2026-12-03T10:00:00Z", "finished_at": null,
 "steps": [{"id": "stop", "state": "done"}, {"id": "unpack", "state": "running"}, {"id": "check", "state": "pending"}]}
```
- `state`: `running`, `done` (new version installed) or `failed` (old version in place).
- `steps` always lists all eleven ids in this order: `stop`, `unpack`, `check`, `switch`, `setup`, `backup`, `database`,
  `instructions`, `agents`, `verify`, `start`. Step states: `pending`, `running`, `done`, `failed`, `skipped`. When no
  carry is needed, `backup`, `database`, `instructions` and `agents` are `skipped`. On failure the failing step is
  `failed` and later steps stay `pending`.
- `message`: null, or one owner-facing sentence. On failure it says why and ends with
  "Qorqbot <from> is running unchanged." when the old version was put back.
- The updater writes `state` `done`/`failed`, `finished_at` and step `start` = `done` just before it hands over to
  `./qorqbot start`.
- Owner-facing labels (dashboard and the updater's status page use the same words):
  `stop` Closing agent sessions · `unpack` Unpacking the new version · `check` Checking the package · `switch` Switching
  to the new version · `setup` Setting up · `backup` Backing up your data · `database` Updating the database ·
  `instructions` Updating agent instructions · `agents` Updating agents · `verify` Checking that everything opens ·
  `start` Starting Qorqbot.

### C4. HTTP API of the service (service part provides, dashboard part uses)
`GET /api/root/app-update` and `POST /api/root/app-update` with body `{"action": "download" | "cancel" | "restart" |
"dismiss"}`. Owner only, same template as `/root/about` (no `Authorization` header, installation owner, `no-store`).
Both answer the usual envelope with this `data`:
```json
{"supported": true, "installed": "1.7.0",
 "available": {"version": "1.8.0", "notes_url": "https://…", "url": "https://qorqbot.com/downloads/"},
 "phase": "idle", "progress": null, "received": 0, "size": null, "message": null,
 "last": {"version": "1.8.0", "from": "1.7.0", "ok": true, "message": null, "at": "2026-12-03T10:04:00Z",
          "steps": [{"id": "stop", "state": "done"}]}}
```
- `supported` false: every other field except `installed` and `available` is as in the idle state and every action is
  refused with `validation_error`.
- `available`: null when no newer release is known (same rule as `account.update_view`).
- `phase`: `idle` (nothing downloaded), `downloading` (`progress` 0 to 99, `received`, `size`), `verifying`, `ready`
  (archive on disk and checked for `available.version`), `failed` (`message` says why; `download` starts again),
  `restarting` (request written, restart asked for).
- `last`: null, or the result of the last in-app update read from the progress file once its `state` is `done` or
  `failed` (`ok` is `state == "done"`). `dismiss` removes the progress file, so `last` becomes null.
- `download` is allowed in `idle` and `failed` with `available` set; `cancel` in `downloading`; `restart` in `ready`;
  `dismiss` always. An action in the wrong phase answers `validation_error` with a plain message and changes nothing.

### C5. The updater's status server (flow part provides, dashboard part uses)
While `--apply-request` works, the updater listens on `127.0.0.1:<port>` (it retries the bind for up to 10 s). Standard
library only. It never reads a request body and no request changes anything.
- A request whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>`: 403.
- `GET /api/root/app-update`: 200, `Cache-Control: no-store`, body
  `{"status": "ok", "data": {"supported": true, "phase": "installing", "install": <the C3 object>}}`.
- `GET /health/live`, `GET /health/ready`: 503.
- Any other `GET` under `/api/`: 503 with
  `{"status": "error", "error": {"code": "updating", "message": "Qorqbot is updating.", "retryable": true}}`.
- Any other `GET`: 200, one self-contained HTML page (no outside files) titled "Qorqbot is updating" that reads
  `/api/root/app-update` every second, shows the steps with the C3 labels, and loads `/` again when the answer is no
  longer `phase: "installing"` or three reads in a row fail.
- Anything that is not `GET`: 503.
The server stops before the updater hands over to `./qorqbot start`.

### C6. Updater command line (flow part)
- `./qorqbot update ARCHIVE --sha256 HEX` and `./qorqbot update --recover`: as today, plus the carry.
- `./qorqbot update --apply-request`: new; takes no other argument; only useful from the launcher's hand-over.

### C7. `update_carry.py` (carry part provides; flow part calls)
Source `qorqut-code/tools/distribution/native_update_carry.py`, shipped as `runtime/update_carry.py` next to
`update.py`. Standard library only (it runs on the system Python with `-I`). `update.py` loads it from its own folder at
start, before any rename.
```python
def run(root, env, record, save, progress, instance_lock) -> bool
def restore(root, record) -> None
class RestoreFailed(RuntimeError)
BACKUP = '.update-staging/carry-backup'   # relative to root
```
- `run` is called by the updater after setup (`prepare`, `initialize`) succeeded with the new runtime at
  `<root>/runtime`, with `.run/app.lock` held. `env` is the launcher's `environment(root, instance / 'home')`.
  `record` is the journal dict of `.run/update.json`; `save(record)` writes it. `progress(step_id, state)` reports a
  C3 step. `instance_lock` is the updater's open, locked file object of `instance-lifetime.lock`.
- `run` asks the new runtime for the plan (C8 `plan`). Not needed: returns False, nothing changed. Refused: raises
  `ValueError(message)`, nothing changed.
- Needed: checks disk space (D10), copies every path of the plan's `backup` list into `<root>/<BACKUP>/`, writes
  `<BACKUP>/BACKUP.json` (format 1, each file's relative path, size and sha256, then `"complete": true` as the last
  write), reads the copy back against the manifest. Only then: `record['phase'] = 'carrying'`,
  `record['carry'] = {'backup': BACKUP, 'paths': [...]}`, `save(record)`. Then it unlocks `instance_lock`, runs C8
  `apply`, and locks `instance_lock` again (non-blocking; failure to lock again is a failure of the update).
  It maps the JSON lines of `apply` to `progress`. Success: returns True and leaves the phase `carrying` (the updater
  sets `complete` after its final gate).
- `apply` failed: `run` calls `restore(root, record)`, sets `record['phase'] = 'switched'`, removes `record['carry']`,
  `save(record)`, and raises `ValueError(message)` (the message from the new runtime). If the restore itself fails it
  raises `RestoreFailed` and leaves the phase `carrying`.
- `restore` puts every backed-up path back exactly as the manifest says and verifies it (same bytes, same file
  modes, nothing extra left in a restored folder, no `-wal`/`-shm` left beside a restored database file that the backup
  does not have). It must be safe to run twice and after an interruption at any point. It keeps existing folders in
  place and replaces their contents, because the product compares saved file identities (`app/qorqut/file_identity.py`);
  the installation must open after a restore with the real identity checks (this is a required test).
- `BACKUP.json` format 1 and `record['carry']` are a contract with later versions: after the switch,
  `./qorqbot update --recover` runs the NEW version's `update.py` and `update_carry.py`.

### C8. Carry command line of the new runtime (carry part provides; `update_carry.py` calls)
Module `qorqut.bootstrap.native_update_carry` in `app/qorqut/bootstrap/`. Called as
`<root>/runtime/venv/bin/python -I -B -m qorqut.bootstrap.native_update_carry <plan|apply> --prepared-root
<root>/runtime --instance-root <root>/instance`, with `env` and `cwd=root`, exactly like `native_update_check` is
called today. It reads the extension selection from `<instance>/config/extensions.json` and the components the way
`native_update_check.check` does.
- `plan`: read-only, takes no instance ownership. The last line on stdout is one JSON object, exit code 0:
  `{"ok": true, "result": {"needed": false}}` or
  `{"ok": true, "result": {"needed": true, "version": "1.8.0", "database": {"store": "base", "pending":
  ["rule_checks"]}, "instructions": {"changes": 12, "commit_first": ["roles/x.md"], "checkpoint_state": false},
  "backup": ["operations/.runtime/operations.sqlite3", "operations/agentic", "…"]}}`
  or a refusal, exit code 1: `{"ok": false, "error": {"code": "…", "message": "<one owner-facing sentence>",
  "details": {}}}`.
  - `needed` is false exactly when the store has no pending step and its digest is the target, and
    `native_update_check` would admit the instruction plan (no change, or provenance only).
  - `backup` lists every path, relative to the instance root, that `apply` may write, files and folders: the store
    with its `-wal`/`-shm`, the authored instruction tree, the instruction runtime folder, the saved proofs folder,
    `config/agentic-layer.json`, `config/agentic-layer-history`, the published artifacts folder, and anything else
    `apply` writes. The carry Worker establishes the exact list from the code and the redeploy scripts' backup
    (`cutover.sh` step 3) and reports it.
  - Refusal codes: `database_unrecognised`, `instruction_conflict` (details name the files), `instructions_unsupported`
    (wrong plan kind, layout migration required, unfinished managed update), `private_folder_missing`,
    `store_refused`.
- `apply`: takes instance ownership itself for its writes; never backs up and never restores. Order:
  1. `{"step": "database"}`: `upgrade.apply` when steps are pending;
  2. `{"step": "instructions"}`: checkpoint the instruction state store's write-ahead log when it is not empty;
     commit the owner's uncommitted instruction edits (D6); `prepare_upgrade`, require it complete without conflicts,
     `apply_upgrade` with an attribution of the installation owner and the reason "Update to Qorqbot <version>";
  3. `{"step": "agents"}`: role and plugin adoption (`package_adoption` plan and apply); any conflict is a failure;
  4. `{"step": "verify"}`: the store opens the way the service opens it, the installation opens with
     `open_installation`, `upgrade.inspect` shows nothing pending, and `native_update_check.check` passes.
  Each `{"step": …}` is one JSON line on stdout when the step starts. The last line is `{"ok": true, "result": {…}}`
  with exit code 0, or `{"ok": false, "error": {"code", "message", "details"}}` with exit code 1. `message` is one
  owner-facing sentence.

### C9. Journal `.run/update.json`
Phases: `prepared` → `switched` → (`carrying`) → `complete`; `restoring` → `restored-before-start`. `recover` treats
`carrying` as: `update_carry.restore(root, record)`, then the existing runtime restore. The launcher's
`require_completed_update` is unchanged, so an interrupted update still stops a start until `--recover` has run.

### C10. `PAYLOAD.json`
`native_build.py` adds `"update": {"carry": 1}`. The Mac app's `updateCompatibility()` no longer answers `schema` when
the INSTALLED payload has `update.carry >= 1`.

## 6. The four parts and who owns which files

Nobody edits a file another part owns. Product modules not listed here (`migration/upgrade.py`,
`migration/package_adoption.py`, `agentic/*`, `service/*`, `account.py` beyond what the service part needs) are not
changed without asking Manager first.

| part | worktree and branch | owns |
|---|---|---|
| carry | `worktrees/in-app-update-carry`, `feature/in-app-update-carry` | new `app/qorqut/bootstrap/native_update_carry.py`; new `tools/distribution/native_update_carry.py`; new tests `app/tests/test_native_update_carry.py`, `tools/distribution/tests/test_native_update_carry_files.py`; new `docs/distribution/UPDATE-CARRY.md` |
| flow | `worktrees/in-app-update-flow`, `feature/in-app-update-flow` | `tools/distribution/native_update.py`, `native_launch.py`, `native_build.py`, files that list runtime contents, `macos_app/electron/engine.js` and its test, `app/tests/test_native_update_check.py`, launcher tests, new tests; `docs/distribution/UPDATES.md`, `docs/ACCOUNT.md`; commits this plan as `docs/distribution/IN-APP-UPDATE-PLAN.md` |
| service | `worktrees/in-app-update-service`, `feature/in-app-update-service` | new `app/qorqut/app_update.py`; the route in `app/qorqut/transport/http.py`; new `app/tests/test_app_update.py` |
| dashboard | `worktrees/in-app-update-dashboard`, `feature/in-app-update-dashboard` | new `dashboard/js/app-update.js`, `dashboard/css/app-update.css`, `dashboard/tests/app-update.test.js`; edits in `dashboard/index.html`, `dashboard/js/account-gate.js`, `dashboard/js/settings.js` and their tests |

All paths are under `qorqut-code/`. The worktrees are under `/home/alp/qorqbot-public/`.

## 7. After the four parts (Manager, not part of the handoffs)

1. Manager reviews each part against this plan and its handoff.
2. Manager merges the four branches into one branch and runs every named test file on the result.
3. A trial on a scratch folder install with two locally built packages, on the owner's word (it needs a package build).
4. Release notes and the release checks (`check_native.py`, `check_posix.py`) get the new cases before a release
   advertises the feature.

## 8. Not in this run

- Our own signature on releases. Today's manual download has the same trust (GitHub over HTTPS).
- Existing installations of 1.7.0 and earlier: their updater is the old one and cannot carry. They reach the first
  version with this feature the way they update today. A bridge is a later decision.
- Merging instruction conflicts, or asking the owner about them.
- A way back after the new version has started.
- The developer's own server on port 1096. It runs under a service manager from git commits and keeps its redeploy
  scripts.
- Automatic updates without a click.
