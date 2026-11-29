# Agent browser management

Every agent uses the installation's one **Shared browser**: one Chrome whose website sign-ins all agents share, each agent
working in its own tabs. There is no browser per agent and nothing to choose.

Ordubashy has full control of it: he sets it up, checks, repairs, restarts and stops it with one MCP operation,
**`agent_browser_manage`**, without asking the owner for approval and without sending the owner to Settings. It is routine
maintenance, not a new privilege: it grants no authority to spend, submit forms, act as the owner or touch another service.

Workers never run it. A worker that is not connected to the browser, or whose connection is broken, gets a structured error
(`browser_not_configured` or `browser_configuration_invalid`) telling them to ask Ordubashy; they report it once and keep using
`browser_turn` afterwards. Ordubashy, given the same error for his own tabs, fixes it himself.

## Operation

```json
{"action": "status"}
{"action": "ensure",  "idempotency_key": "setup-1"}
{"action": "repair",  "idempotency_key": "fix-1"}
{"action": "restart", "idempotency_key": "restart-1"}
{"action": "stop",    "idempotency_key": "stop-1"}
```

The operation takes only an action: there is one browser, so there is no agent to name. There is no path, executable,
endpoint, flag, port, service name or shell argument either: the host derives all of them. Mutations need an
`idempotency_key` (1–200 printable characters); `status` needs none and changes nothing.

| Action | Effect |
| --- | --- |
| `status` | Reports `missing`, `healthy`, `stopped`, `busy`, `target_missing`, `conflict`, `invalid` or `unsupported`, the next action, each permanent agent's connection, and what this computer has for the browser (below). |
| `ensure` | What the Settings card's **Retry setup** does. Starts the download of [Qorqbot's own Chrome](#qorqbots-own-chrome) when it is missing and the browser runs on it; creates the Shared browser when there is none (on the installed Google Chrome; without it `google_chrome_needed`, see below); starts it when it is stopped; connects every permanent agent to it (its record and its generated `browser.json`); leaves a healthy browser untouched. Repeating it never duplicates a browser. |
| `repair` | As `ensure`; also writes the browser's own target file again when it is missing, unreadable or differs from the ownership record, reserves the browser again when the ownership record cannot be read (the profile and its sign-ins are kept), and restarts the browser when it does not answer. A healthy browser is a no-op. |
| `restart` | Restarts the Shared browser, for every agent. Refused with `browser_in_use` while a browser command is running. |
| `stop` | Stops the Shared browser, for every agent. Same refusal while a command runs. Automatic setup leaves a browser stopped this way off until `ensure`. |

`agents` in every answer lists Ordubashy and each active permanent worker with `connected`. An agent that cannot be
connected has a `problem` instead (its folder is not there until the agent has been started once; nothing is written
through a symbolic link). One agent's problem never fails the action for the others. `ensure`, `repair` and `restart`
connect an agent by replacing whatever `browser.json` its workspace had, so an agent that was given a browser by hand
is moved to the Shared browser too; that other browser is not stopped and its profile is not touched.

Through MCP the answer also carries `setup`, the facts the Settings card shows: `tool_installed`, `chrome_installed`,
`own_chrome` (`state` and what it means: `ready`, `downloading`, `waiting`, `failed`, `unusable`, `unsupported`,
`not_needed` or `not_used`), and `last_failure` when the last setup failed. Ordubashy asks the owner only for what these
say needs them: installing Google Chrome where there is none (`chrome_installed` false, or `google_chrome_needed`), installing again the Chrome the browser was
created on when it is gone (`browser_chrome_missing`), or restarting the computer when an unidentifiable browser process
holds the profile (`browser_state_unverified`).

A receipt names the action, whether anything changed, the resulting state, that the profile was preserved, a bounded
diagnostic and the verification result. The browser is reported `healthy` only when a real, bounded CDP health check
succeeds *and* the answering process is the exact supervised Chrome that owns the port (recorded boot-bound identities plus
listener ownership); another process answering CDP on that port is reported as such (`stopped`), never adopted, stopped or
called healthy. A failed or timed-out start is reported as a failure, never as ready. No cookies, page content, credentials or arbitrary logs
are returned. A repeated key replays the saved receipt (`"replayed": true`); a restart or stop whose earlier attempt did not
report completion is reported `"outcome": "uncertain"` with the current state and is not repeated blindly.

Only the configured Ordubashy (and the installation owner, outside MCP) may manage. Every other agent is refused; a worker
with an `allow` override is still refused, and an explicit `deny` override on Ordubashy is honored. The agents that are
connected are Ordubashy and every *active permanent global worker*, including workers created later; the Learning Applier,
inactive workers are not.

## The managed headless browser

The first `ensure` creates the Shared browser, a **headless managed browser**:

* one persistent headless Chrome (normal sandbox — never `--no-sandbox`), loopback CDP only, starting on `about:blank`.
  It is the first of: the installation's explicit Chrome (`QORQUT_CHROME_EXECUTABLE`, or a runtime that bundles Chrome,
  `QORQUT_NATIVE_ROOT`); else the installed Google Chrome (`google-chrome-stable` or `google-chrome` on `PATH`, on a Mac
  `/Applications/Google Chrome.app`). Nothing else: Chromium and [Qorqbot's own Chrome](#qorqbots-own-chrome) are never
  chosen for a new browser. Without Google Chrome no browser is created: `status` reports `unsupported` with the advice
  to tell the owner, `ensure` returns `google_chrome_needed`, Settings and a dashboard notice ask the owner to install
  Google Chrome, and the automatic setup loop looks for it every 10 seconds instead of every two minutes (a file
  lookup, no Chrome started, no growing wait) and creates the browser on the first pass that finds it. The choice is saved in the browser's ownership record;
* Chrome's own leaked-password check turned off in the profile's preferences (`profile.password_manager_leak_detection`),
  set by the supervisor before each start. When a password used to sign in is on Google's list of leaked passwords,
  Chrome opens a "Change your password" dialog over the tab; a headless browser never draws it, nobody can close it, and
  the tab then takes no input at all, the owner's clicks and keys in the live view and the agent's own. Qorqbot's
  [saved sign-ins](#website-sign-in) do not use Chrome's password manager;
* the user agent of a visible Chrome. Left alone, a headless Chrome writes `HeadlessChrome` where a visible one writes
  `Chrome`, and websites refuse it for that word: sign-up pages that turned this browser away on 2026-11-22 opened in the
  same browser without it. The supervisor asks the Chrome it is about to start for its version
  (`--version`) and starts it with `--user-agent=` set to what a visible window of that version sends on this platform.
  Pages and their workers read that value.
  It follows a Chrome update at the browser's next start; a running browser keeps what it started with. When Chrome
  does not say its version the browser starts as before and the supervisor's log says so. Chrome answers less to a page
  that asks for the details while this is set: the full version list, the full version and the architecture come back
  empty, and their `Sec-CH-UA-*` request headers are not sent. The brand list (`Sec-CH-UA`) is unchanged;
* one profile at `operations/.runtime/agent-browsers/da69c2a4-cd9c-5aa7-9a94-176338b13618/profile`, kept private (`0700`).
  That fixed identifier is not an agent and cannot be managed by that identifier;
* a CDP port from the reserved range **20400–21399** (project browsers use 19400–20399). The port is chosen *and* the
  browser's ownership record written as one step under a global allocation lock (released before Chrome starts); a port
  saved in another ownership record, configured in any workspace or deployment file, or with a live listener is skipped. A reservation interrupted before the browser ran is picked up again by the next `ensure`/`repair`;
* a host-owned supervisor (`python -m qorqut.browser.agent_supervisor --state <dir>`) run as a **transient systemd user
  service** (`systemd-run --user --unit=qorqut-agent-browser-<installation hash>-<worker UUID>.service --collect`, fixed argv and
  environment, no shell). It therefore lives outside the application service's cgroup and **survives application restarts and
  releases**. A unit that is already running is reused, never duplicated. The supervisor holds a per-browser process lock, records
  boot-bound identities for itself and Chrome, and publishes `ready` only after the CDP endpoint answers *and* that exact Chrome
  owns the listener;
* the user manager does not share the application service's mount namespace. When the service sees its instance through a
  private bind mount (`BindPaths=`), the supervisor is started with the directory's path on the underlying filesystem and is
  told the path the ownership record was written with (`--recorded-state <dir>`), so both sides read and lock the same files.
  An agent's `upload` names its files to Chrome by the same translation (see Uploads in
  [BROWSER-CONTROL.md](BROWSER-CONTROL.md));
* Chrome's temporary directory is `<dir>/tmp` when its singleton socket path fits a Unix socket address, and otherwise a
  private `qorqut-browser-<hash>` directory under `/run/user/<uid>` (Chrome aborts on a longer socket path);
* a generated `.qorqut/browser.json` (unchanged schema: `schema_version`, `cdp_endpoint`, `runtime_dir`) written only after
  the browser is verified, using the installation's pinned browser runtime.

Ownership (`meta.json`) is written before launch, so a timeout can never lead to a second browser. A random listener on the
reserved port is never adopted; processes are signalled only by their recorded identity, never by port, name or unverified PID.
The supervisor asks Chrome to close itself over DevTools before terminating it, but only when the Chrome it launched owns the port's listener; anything else answering there is left alone. Chrome's profile lock files are never removed. An agent's browser commands re-check the managed identity under the use lock,
so a worker never talks to a foreign process that took over a dead browser's port; it gets `browser_not_ready` pointing to
Ordubashy. After a host reboot (or any other loss) `status` reports `stopped` and `repair`/`ensure` starts the same profile
again. `stop` ends exactly that supervisor (and, only if it ignored the stop, exactly its derived unit).

## How agents use it

* Every agent shares the browser's cookies and website sign-ins. Each agent's commands run pinned to that agent's own tab
  (`agent-browser --pin-tab`): its first command opens a new tab, and a closed tab is reported as `tab_gone`, never replaced
  by another agent's tab. The reply then tells the agent to open a new tab with `tab-new <url>` and continue there
  (`agent_browser.explain`). The tabs are not hidden: `tab-list` shows them all.
* An agent is connected by the record `agent-browsers/<agent UUID>/shared.json` and its generated `.qorqut/browser.json`,
  which holds the Shared endpoint and `"shared": true`. `ensure` writes both. A command is refused
  (`browser_configuration_invalid`) when the record and the target file disagree.
* `ensure` and `repair` end in the same state from whatever step an interrupted run stopped at. A damaged `shared.json` is
  replaced, not trusted. A `shared.json` that is a symbolic link is refused and never written through.
* Automatic setup (at start and in the background) connects every active permanent agent, so a new agent needs no step.
* Results carry `"browser": "shared"`.
* **No fallback.** When the Shared browser is stopped or broken, the agents' commands fail with `browser_not_ready`. Nothing
  points an agent at any other browser.
* A browser the operator once installed by hand for one agent is not kept: see
  [Browsers installed by hand](#browsers-installed-by-hand).
* Owner sign-in in a window stops the Shared Chrome, so every agent waits until the window is closed. A sign-in through
  the live view (see [Website sign-in](#website-sign-in)) stops nothing.
* Settings shows whether the browser is ready and offers Retry setup; there is nothing to choose. Ordubashy does the same
  with `ensure`, so the owner does not have to open Settings.

## The owner's live view

The dashboard's Browser tab of a global agent shows that agent's managed browser live when no viewer is configured for it
(`qorqut/browser/live.py`, `dashboard/js/agent-browser-live.js`). Owner's dashboard only; not an operation.

| Route under `/api/root/agents/<agent UUID>/browser-live` | Does |
| --- | --- |
| `GET` | Lists the browser's open pages (`id`, `title`, `url`, and `agent`: the name of the agent whose browser session uses the tab, when one does) and `control`: the owner's take-over, or `null`. |
| `GET /stream?tab=<id>&width=<pixels>&page=<w>x<h>` | Server-sent events: `open` (the view's id), `tabs`, `frame` (a JPEG, its number `n` and the page's size in CSS pixels, at most 20 a second), `control` (the take-over began or ended), `closed`, or `refused` (`code`, `message`) when the view could not be opened. `width` (optional) is how wide the dashboard draws the picture, in its screen's pixels: the JPEG is no wider. `page` (optional) is the stage's size in CSS pixels: the page itself is given that size (see below). |
| `POST /input` | `{"view": ..., "events": [...], "order": n}`: pointer, wheel, key and inserted-text events for that view's tab. `order` (optional) is the batch's place among the view's batches, from 1. Renews a take-over. |
| `POST /received` | `{"view": ..., "picture": n, "width": pixels, "page": [w, h]}`: the dashboard has received picture `n`; `width` (optional) is a new width to draw at, `page` (optional) the stage's new size. |
| `POST /navigate` | `{"tab": <id>, "action": "back" \| "forward" \| "reload"}`: the owner's Back, Forward or Reload of that tab. Answers `moved: false` at the end of the tab's history. |
| `POST /close-tab` | `{"tab": <id>}`: closes the tab in Chrome itself (DevTools `Target.closeTarget`), not only the view of it. A tab that is not open is `not_found`. |
| `POST /control` | `{"action": "take" \| "hand_back", "tab": <id>}` (`tab` optional): take the Shared browser over, or hand it back ([below](#the-owner-takes-over)). Answers `{"control": {...}}` or `{"control": null}`; both are idempotent. |

A body that is not a JSON object is `invalid_request` (400); unknown or missing fields, an unknown `action` and a malformed tab
id are `validation_error` (422). Every route is the installation owner's, from this dashboard only, as the first four.

* It uses Chrome's DevTools port directly, never `agent-browser`: it opens no tab, holds no lock and does not pause the
  agent. The agent and the owner can act on the same page at the same time.
* Chrome draws only the front tab, so opening a view brings its tab to the front. Other tabs keep working but run as
  background tabs.
* The list shows every tab of the Shared browser, under every agent's Browser tab. A tab an agent's browser session is
  bound to is named with that agent (`live.owners`: each session's folder is under `browser-turns/<agent>/` and
  `agent-browser` records the session's tab in `<session>.target`, the file the idle-tab sweeper reads). A tab no session
  holds (one the owner or a website opened) has no agent.
* **The page fits the view.** When a view opens, and whenever its stage changes size (a pane dragged, the window resized, full
  screen), the dashboard sends the stage's size and the server sizes the real window of that tab to it (DevTools
  `Browser.getWindowForTarget` and `Browser.setWindowBounds`, which headless Chrome supports; the toolbar room a headless window
  counts is added). The size is kept within 800x600 and 3840x2400 CSS pixels; the dashboard waits 0.3 s for a resize to settle.
  A stage smaller than 800x600 gets the 800x600 page and the dashboard draws the picture smaller, fitted whole (as
  `object-fit: contain`, never enlarged), so no part of the page is ever cut off; the pointer still maps to the page. The window
  is shared by the tabs in it, so the agents' pages have that size too while the owner watches; when the last view of a window
  closes, the window gets its earlier size back. A page whose viewport an agent overrode with `resize` keeps that size.
* **Controls in the view's bar:** Back, Forward and Reload of the page (`/navigate`; the round-arrows button at the end only
  reconnects the live view and does not reload the page), the tab picker, Take over / Hand back, Full screen, and Close tab,
  which asks first and then closes the tab in Chrome (`/close-tab`); the view then shows another open tab, or that the browser
  has none. Full screen covers the dashboard's whole window (a fixed layer, the same in the Mac app and a web browser, not the
  browser's Fullscreen API); the same button or Escape (outside the picture) ends it.
* A stream ends when its tab closes or the connection drops; the dashboard does not reconnect by itself.
* The port is handed out only while the browser's supervisor reports `ready` (the exact supervised Chrome owns it); otherwise the
  route answers `browser_not_ready`. All four routes refuse a request that is not from this dashboard (`Sec-Fetch-Site` other
  than `same-origin`), as the change feed does.
* At most 4 views of one agent and 16 in all are open at once; another is refused with `busy` ("Too many browser views are
  open…") and nothing already open is closed. The view is opened when the stream starts, and opening and closing are one unit, so
  a request cancelled early leaves nothing behind.
* Pictures arriving faster than 20 a second are acknowledged and only the newest is kept; it is shown when the interval has
  passed, so a page that stands still never leaves a stale picture.
* Pictures go at the pace of the owner's connection. A page that keeps moving (a spinner is enough) offers a full picture 20
  times a second; over a slow or distant connection they queued on the way and the owner saw the page seconds late, their own
  typing included. So the dashboard reports each picture it receives, and at most 2 are on the way at once: meanwhile the
  newest waits on the server and replaces the ones before it. A picture not reported within 3 seconds stops holding the next
  one back. A dashboard page that never reports (loaded before this existed) is sent every picture, as before.
* The picture is sent no wider than the dashboard draws it (Chrome scales it; it is never enlarged), and the dashboard lays it
  out at the page's size whatever size it came at. When the stage changes width the dashboard says so and the pictures start
  again at the new width.
* Input does not wait for answers: each batch is sent as it happens, numbered, with at most 4 on the way, and the view applies
  them in their numbered order whatever order the requests arrive in. A batch waits 1 second for a missing earlier one, then
  goes on; a late one is still applied. Pointer moves alone wait until no request is on the way and collapse into the latest
  position meanwhile.
* In the dashboard: a double or triple click is counted by the dashboard (browsers report no count on pointer events); AltGr
  characters are typed rather than sent as Ctrl+Alt; the wheel is forwarded only over the picture once it is live; Escape pressed
  twice within 0.6 s leaves the picture so Tab moves on (the first Escape still reaches the page; the hint is in the note above
  the picture). If finding the agent's configured viewer fails, the error is shown, not the live view.
* Watching is use: a tab with an open view is not [unloaded as idle](#idle-tabs-and-cookie-banners), and opening a view
  on an unloaded tab loads its page again without waiting for it, so the owner sees it load.
* The live view is how the owner signs in to a website, on every computer ([website sign-in](#website-sign-in)).

### The owner takes over

Take over (in the view's bar, `POST /control`) stops the agents from acting in the Shared browser while the owner does
something by hand, such as signing in or paying (`qorqut/browser/takeover.py`).

* While it holds, an agent's browser command that acts on a page (navigation, clicks, typing, scrolling, tab changes, `eval`,
  `wait`, `captcha`...) is refused before anything runs, with the error code `owner_in_control` (HTTP 422) and a message that
  tells the agent not to retry and to wait for the owner or ask in chat. Commands that only read still run: `tab-list`, `read`,
  `observe`, `snapshot`, `get`, `screenshot`, `console`, `find` with no action or with `text`, and `tab-reference`. A batch
  (`commands`) with one acting command is refused whole, before its first command runs. The check is in `BrowserAccess`
  (single, batch and delegated-turn commands), and it applies only when the target agent's saved browser is the Shared
  browser (`agent_browsers.uses_shared`, the choice the target file is also held to); an agent on a browser of its own
  and a managed desktop are not held.
* Ordubashy's `website_sign_in` `open` (a new tab) and `sign_out` (deleting the site's cookies and storage), and the same
  sign-out through `settings_set` `website_sign_out`, are refused the same way before anything reaches the browser;
  `website_sign_in` `status` still answers. The owner's own sign-out in Settings is not held.
* The state is `owner-control.json` in the Shared browser's state directory (`{"owner_control": true, "since", "tab",
  "last_input"}`, mode 0600), so a restart of the service keeps it.
* It ends when the owner presses Hand back, or by itself 30 minutes after the owner's last input in a live view (each
  `/input` renews it, written at most every 30 s). Taking over again keeps its start; handing back twice is the same as once.
* It holds commands that start after it, each command of a batch included (a batch stops at the first one held, with
  `stopped.reason` `owner_in_control`, and reports what already ran). A command already running when the owner takes
  over (at most 45 s) finishes; taking over does not wait for it.
* The view shows a banner while it holds, in every open view; a view learns of a change made elsewhere within 2 s
  (the stream's `control` event).

## Website sign-in

`website_sign_in` (Ordubashy only, MCP) connects the owner's account on a website in the Shared browser, so every agent
has the sign-in. `open` and `sign_out` take a `site` (a domain or its https sign-in address) and nothing else. `status` lists
the sites recorded for the browser.

* `open` opens the sign-in address in a new tab of the Shared browser, on every computer, and answers
  `{"opened": "slack.com", "where": "live_view", "agent": "Ordubashy", "next": "..."}`. `agent` is the caller, whose **Browser** tab
  the owner opens in the dashboard ([the live view](#the-owners-live-view)); the site's page is among that tab's pages, and the
  panel shows the first listed page when it opens. `next` carries the instruction: wait until the owner says they are done, then
  open the site and check; ask for a password or code only if the owner cannot use the live view. It adds that every agent
  on the Shared browser shows the same pages.
* **How the tab is opened.** Over DevTools on the browser itself (`Target.createTarget`), as the live view reaches it, and not
  with an `agent-browser` command. Nothing is stopped, restarted or paused, no lock is taken, and `setup` keeps looking after
  the browser. A command would navigate the tab of some session, which may be the page an agent is
  working in. A tab made over DevTools is bound to no session (`idle_tabs`: a session is bound to its tab's id), so the tab an
  agent works in is not touched. As with any open view, a tab nobody uses is unloaded after 30
  minutes and loads again when the owner opens it. The port is used only while the browser's supervisor reports the exact
  Chrome ready; otherwise the answer is `browser_not_ready`, as for the live view.
* **`status` and what "signed in" means.** Qorqbot cannot see that the owner has signed in. It records the site when its page
  opens, so the site is listed with `session_saved` as before: only whether the
  browser holds cookies of that site, which many sites set before login. Settings shows it under "Websites your agents can use
  as you" as "No session" until such cookies appear. The agent is told to rely on the owner saying they are done and on its own
  look at the page. `sign_out` works unchanged on a site opened this way.
* **Session cookies.** The owner signs in in the agent's own running Chrome, so no cookies are copied. Qorqbot never learns
  when the owner is done and cannot. A login that only has cookies that end with the browser session may therefore not survive
  a restart of that browser, as when an agent signs in itself on a server; the agent signs in again then. Not tested.
* A repeated `open` for the same site opens another tab and lists the site once. Only Ordubashy may call the tool, as before.

### Saved sign-ins

The owner can save a website sign-in (site, username or email, password) in **Settings > Saved sign-ins**, and any agent
with browser control then signs in to that site itself, without asking, and without the password ever reaching the agent.

* **Store.** `qorqut/saved_sign_ins.py`: `<instance>/private/sign-ins/`, a 0700 folder, one 0600 JSON file per entry
  `{version: 1, id, site, username, password, created_at, updated_at}`, under the owner-private file rules of
  `private_files` (no symlinks, owner-only modes, a size bound on every read; an entry that fails any check is skipped and
  counted as `unreadable`). `site` is a lowercase host without scheme, port, path or a leading `www.`; a pasted address is
  reduced to its host. Username up to 320 characters, password up to 1024, each on one line. Nothing logs a value.
* **Owner routes.** `GET /api/root/sign-ins` -> `{sign_ins: [{id, site, username, created_at, updated_at}], unreadable}`
  (never a password); `POST /api/root/sign-ins` `{id?, site, username, password?}` adds an entry (password required) or
  changes one (`id`; an empty or missing password keeps the saved one) and answers `{sign_in}` without the password;
  `DELETE /api/root/sign-ins/<id>` -> `{deleted}`. Owner's dashboard only, like the neighbouring Settings routes: any
  `Authorization` header and anyone but the installation owner are refused (403 `forbidden`); bad fields are 422
  `validation_error` with `field_errors`; a body that is not an object is 400 `invalid_request`. One site and username is
  saved once. Every reply is `Cache-Control: private, no-store`.
* **`sign-in-list`** (a `browser_turn` command, alone, no arguments) answers `{"sign_ins": [{"site", "username"}], "next"}`:
  the saved sites and usernames, never a password.
* **`sign-in-fill <ref> username|password [username]`** (alone, as `command`; refused inside `commands`) puts the saved
  value into the field `ref` of the caller's tab. The service runs `focus <ref>` with `agent-browser`, then connects to the
  session's own tab over DevTools on the loopback port (the tab the session is bound to, as for `captcha`), and, holding the
  session's command lock, makes an isolated world in the page (`Page.createIsolatedWorld`: the page's document with
  JavaScript globals of its own, so the page's scripts cannot change what the check uses) and looks at the page's address
  and focused field to choose the saved sign-in. Then one function, in one JavaScript task (`Runtime.callFunctionOn`, the
  value passed as an argument, never written into the source), checks again and types: it fills only when the address is
  https and its host is the saved site or a subdomain of it (`google.com` covers `accounts.google.com`, never
  `evilgoogle.com` or `google.com.evil.com`; the rule of `saved_sign_ins.matches`), a password only into an enabled,
  writable `input type=password`, and a username only into a text, email or telephone input of the page itself (not a
  frame). It selects the field's text, types with `document.execCommand('insertText')` and answers only the field's new
  length (never the value). No navigation can fall between the check and the typing: one that came earlier removes the
  world, and the call fails without typing. The secret is on no command line, in no file but the store, on no standard
  output or error, in no log line and in no reply. The reply is
  `{"filled", "site", "username", "next"}`, or exit 1 with `{"reason"}`: not https, no saved sign-in for this site (a
  mismatching site gives the same answer), several saved for the site (the usernames are named; send the username as the
  last word), wrong kind of field, a field in a frame, a read-only field, a page that changed after the look, or a field
  that kept only part of the value.
* **No reply shows a saved password.** `BrowserAccess.worker`, which every agent browser call passes through (native and
  delegated, MCP and HTTP), reads the store once per call (`saved_sign_ins.redactor`) and replaces every saved password of
  4 characters or more, as typed and as JSON escapes it, with `[saved password hidden]` in the reply: `stdout` and
  `stderr` of a command and of each batch result (before they are cut to size), a delegated turn's outcome (before it is
  stored), an artifact's text (before it is paged) and an error's message. Image data passes unchanged. A store that
  cannot be read refuses the reply. So `get value`, `eval` or `read` on a filled password field shows the marker, and
  the agents' instructions say a password field cannot be read back.
* **Claude Code agents are blocked from opening the store.** `bootstrap/preparation.py` (`sign_in_store_guard`) adds
  `Read(//<store>/**)`, `Edit(//<store>/**)` and `Bash(*private/sign-ins*)` to the `permissions.deny` of both Claude Code
  settings files every agent gets (`.claude/settings.local.json` and `.qorqut/claude-launch-settings.json`, the
  `bypassPermissions` launch file), and the store to Codex's `filesystem` deny list beside `.runtime`. Claude Code
  enforces deny rules in `bypassPermissions` mode as well. Codex binds its deny list only in its scoped permission mode:
  in Full Access (the default) Codex has no filesystem rules at all, so nothing but the instructions keeps it away.
* **What it does not stop.** Agents run as the same computer user, so file modes keep the passwords from other users,
  not from software running as the owner. The Claude Code Bash rule matches the command's text, so a shell command that
  reaches the folder without naming it (`cd private; cat sign-ins/*`, a glob, a variable, a script) passes it, and Codex in
  Full Access (its default) has no filesystem rules at all: an agent with full computer access could still read the file.
  The reply redaction matches the password however a reply wrote it as long as its letters and digits are kept: JSON,
  HTML and URL encoding, stacked any number of times, change only the other characters, so the password's runs of
  letters and digits are matched in order with each other character allowed to be any short run of escapes. Text that
  differs from a saved password only in its symbols is hidden too. Not caught: page script that changes the letters or
  digits (reversed, base64, upper case) or wraps one encoding inside a different one (an HTML entity then URL-encoded),
  a password with fewer than four ASCII letters and digits (mostly non-Latin letters, say) read back in an encoding
  its listed forms do not have, and rare escapes of the symbols before its first or after its last letter or digit
  (CSS or octal escapes, entities without a semicolon). A password ending in a backslash read back inside two levels
  of JSON leaves that reply unparseable, though hidden, and neither is a screenshot of a field that shows its text. The agents' instructions forbid all
  of these.
* **Matching in Settings.** Each row says "Fills on <site> and its subdomains". The add form says to save `google.com`
  for Gmail or Google, and when the site typed is one whose sign-in page is elsewhere (`gmail.com`, `googlemail.com`,
  `mail.google.com`, `youtube.com`) it says that Google's sign-in page is `accounts.google.com` and offers a button that
  puts `google.com` in the field; what the owner typed is never changed without that click.

### Passkeys and security keys

An agent cannot use a passkey or security key: it lives on the owner's device. When a site asks for one (Google: "Use your
passkey to confirm it's really you"), the browser skill tells the agent not to wait on that screen but to choose "Try another
way" (or the site's equivalent) and to prefer, in order: the password (`sign-in-fill` when saved), a code sent to the owner's
phone or email (asked for in Chat), and a "Yes, it's me" prompt the owner approves on their phone. Only when the site offers
nothing else does the agent ask the owner to take over the tab in the live view (`tab-reference` and a browser-action
Signoff).

## Qorqbot's own Chrome

One pinned [Chrome for Testing](https://googlechromelabs.github.io/chrome-for-testing/) build
(`qorqut/browser/managed_chrome.py`), kept only for a browser created on it by an earlier version. No new browser is
created on it, on any computer: new browsers need the installed Google Chrome, which updates itself and reports itself as
Google Chrome, where Chrome for Testing reports Chromium and stays at its pin.

* **Where.** `operations/.runtime/chrome/<version>-<platform>/` holds a build (the archive's own folder plus
  `installed.json`); `operations/.runtime/chrome/current` is a symbolic link to the build in use. Platforms: `linux64`,
  `mac-arm64`, `mac-x64`, the ones Qorqbot is packaged for.
* **When.** The automatic browser setup loop (`setup.ensure_all`, every two minutes, and the owner's Retry setup) starts
  the download in a background thread and does not wait for it, when it is needed (`managed_chrome.needed`): a browser's
  ownership record runs on the build (then it is kept at the pin as before), or a record cannot be read. Any other
  computer downloads nothing, starts no check and shows no failure for it, with or without Google Chrome. A failure is
  retried with the same growing wait as an agent's browser (4 minutes doubling to one hour); Retry setup tries at once.
* **Checks.** The archive's SHA-256 must equal the pin before anything is extracted. Extraction writes only folders,
  regular files and links that stay inside the build, each file created new and never through a link. The finished build
  is published by one rename, so an interrupted download or extraction leaves only a `.staging-*` folder that the next
  run removes. The build is then started once, headless with its normal sandbox and a throwaway profile, and `current`
  is set only when that works. Running again with the pinned build in use does nothing.
* **Which Chrome a browser uses.** A browser created on the build by an earlier version records
  `.../chrome/current/...`. A browser that already exists keeps the Chrome in its ownership record: a profile last opened by a newer Chrome can lose data in an
  older one (measured: local storage written by Chrome 158 was gone after Chrome 153 opened the profile; cookies
  survived), and the installed Chrome updates itself past the pin. So a browser on Qorqbot's own build stays on it when
  Google Chrome is installed later, and a browser on Google Chrome is not moved to the build when Google Chrome is
  removed: its start then fails with `browser_chrome_missing`, Settings asks the owner to install that Chrome again, and
  the profile and its sign-ins are kept. `QORQUT_CHROME_EXECUTABLE` and a runtime that bundles Chrome
  (`QORQUT_NATIVE_ROOT`) are explicit choices: nothing is downloaded and nothing replaces them.
* **When it cannot start.** A build that does not start here stays on disk unselected. Settings then says why in plain
  words. Two known causes on Linux: missing
  system libraries, and Ubuntu 23.10 or later, where AppArmor denies user namespaces to programs outside the system
  folders, so the downloaded build reports `No usable sandbox!` while `/usr/bin/google-chrome-stable` works.
  `--no-sandbox` is never added.
* **A build is never removed while a record points into it.** Replacing a damaged build of the pinned version and removing a
  superseded one both leave any build that a browser's ownership record points into (`current` counts as the build it links to);
  an unreadable record leaves everything. A damaged build in that situation is replaced once no record points into it.
* **A computer that cannot start it is not asked every hour.** When the start check fails because of a denied sandbox or missing
  system libraries, `chrome/start-failed.json` records it for this pin and the automatic loop repeats the explanation without
  starting Chrome. Retry setup and a new pin check again; a failure that may pass by itself (not starting for another reason) is
  not recorded.
* **No automatic update.** Chrome for Testing does not update itself. The version changes only with the pin; a browser
  moves to a new pin the next time it starts, and a superseded build is deleted once no process runs from it.
* **Differences from Google Chrome.** In a visible window it shows a banner that it is for automated
  testing. It honours `--load-extension` (with `--disable-extensions-except`), which Google Chrome 137 and later ignore.

Settings reports `managed_chrome` in `/api/root/browser-setup`: `state` is `ready` (installed and started here),
`downloading`, `waiting`, `failed` (download or install; retried), `unusable` (does not start here), `unsupported` (no
build for this computer), `not_needed` (no browser runs on it, so it is not downloaded; the `explanation` says Google
Chrome is used, or that it is needed) or `not_used` (explicit Chrome), with an `explanation` for the owner and a
`diagnostic`. `chrome_installed` there and in `/api/root/about` is false when the browser has no Chrome it may run on
(`managed_chrome.chrome_available`: no explicit choice, no Google Chrome, and no existing browser whose own build can
still be used here or whose other recorded Chrome is still installed).

### Changing the pinned version

1. Pick the Stable version from the Chrome for Testing page (it must exist for all three platforms).
2. `python -m qorqut.browser.managed_chrome hashes <version>` downloads the three archives and prints the new
   `ARCHIVES` entries. Chrome for Testing publishes no checksums, so these hashes are "what was downloaded that day":
   compare the sizes and, when in doubt, download on a second network.
3. Set `VERSION` and `ARCHIVES` in `managed_chrome.py`, run `tests.test_managed_chrome`, and check the pinned
   `agent-browser` against the new build (open, snapshot, click).
4. After the release each installation with a browser on the build downloads the new one by itself; the old one stays
   in use until then.

## Idle tabs and cookie banners

Each managed browser's supervisor also looks after its pages (`qorqut/browser/idle_tabs.py`, `cookie_banners.py`); agents
need no instruction for either.

* **Idle tabs.** A web tab that no session used, that the owner did not watch and whose address did not change for 30
  minutes is unloaded: the same tab goes to a small "Idle" page, so its identifier and the agent's binding to it stay.
  The agent's next command loads the page again (one history step back). Within about 10 minutes the page returns
  exactly as it was; later it reloads.
* **What counts as use.** An agent's command: it sets the modification time of its `agent-browser` session file
  (`<session>.target`). The supervisor's home is its browser's state directory, so the application hands each
  supervisor it starts the directories its own commands keep those files in (`QORQUT_BROWSER_SESSION_DIRECTORIES` in the
  unit's environment). A command run from a shell whose runtime or home directory is neither the application's nor
  `/run/user/<uid>` is not seen. And the owner's live view: while a view is open it renews an empty file named by the
  tab in `agent-browsers/<browser>/watched/` about once a minute; the supervisor removes a file older than the limit.
* **A page that wants to be asked before it is left** (a `beforeunload` handler: unsaved work) is not unloaded and not
  asked; it is looked at again after another 30 minutes. Should the question come up all the same (a frame inside the
  page asks), it is answered "stay" so that it cannot block the page, unless `agent-browser`, which answers every
  dialog of a browser it is connected to with "leave", was first; then the tab is unloaded like any other.
* **Many unloaded tabs.** A command of a session that has no tab yet (an operator-installed browser only) loads every unloaded tab again,
  and waits 15 seconds at most for all of them together.
* **Cookie banners.** A banner is refused when it offers a refusal; it is never accepted, and a page without a refusal
  control is left alone. The refusal must sit in a box named after a known consent tool (small), or in a box that floats
  (fixed, sticky, dialog), is small and talks about cookies or consent; a name such as `cookie-settings` or `gdpr` is not
  evidence on its own, so an admin page's "Reject" button is not clicked. A refusal drawn as a link to another address is
  not followed.
* A browser gets both when it next starts. The supervisor's log (the unit's journal; `supervisor.log` in a folder
  installation) says once that both run, or once why they do not (its Python cannot import `websockets`), and the first
  failure of each afterwards.

## Preservation

Profiles, cookies and logins survive `restart`, `stop` and `repair`. There is no delete action: nothing wipes a profile.
The browser's own target file and ownership record are the manager's alone: `ensure` leaves them untouched and reports
`conflict` or `invalid` when they disagree or cannot be read, and only `repair` writes them again. A repaired ownership
record may name a different port; the profile directory is always the same one.

## Ordubashy using a worker's tabs

`agent_browser_manage` only maintains the browser. To work in a worker's tabs, for example to check there that the owner has signed in to
a website (see [Website sign-in](#website-sign-in)), the configured Ordubashy selects it with `browser_turn`: `list` names each active permanent worker's
tabs under the worker's agent ID, and `acquire` with `protocol: "handles"` and that `browser_id` returns a handle bound to
it. Every call with that handle proves afresh that the caller is the configured Ordubashy and that the worker is still an
active permanent worker. Commands hold the browser's use lock like the worker's own, so a restart or stop is refused while one
runs, and artifacts stay in Ordubashy's own folder. No other agent can select another agent's tabs. This is the one place an agent ID still selects anything. The worker's own access
is not paused, so the worker waits while Ordubashy works there.

## Browsers installed by hand

There is no other browser. Earlier versions left alone a browser the operator had installed for one agent (a hand-written
`.qorqut/browser.json`, or a systemd unit registered with `python -m qorqut.browser.agent_binding`). That is removed: such
an agent is connected to the Shared browser by the next `ensure` (automatic setup runs one within two minutes of start),
its target file is replaced, and its old ownership record is ignored. The old browser's service and profile are not
stopped or deleted; the operator disables that service. Sign-ins made in the old profile are not carried over: the owner
signs in again through Ordubashy.

## Installation requirements

* Google Chrome installed (`google-chrome-stable` or `google-chrome` on `PATH`, on a Mac `/Applications/Google
  Chrome.app`), unless the installation names its own Chrome; and the installation's pinned browser runtime prepared.
  Without Google Chrome `status` reports `unsupported` and `ensure` returns `google_chrome_needed`; without the runtime,
  `browser_capability_missing`.
* User namespaces available to the application user so Chrome's normal sandbox works.
* A running **systemd user manager for the application user**, reachable from the application service: lingering enabled
  (`loginctl enable-linger <application-user>`) and `/run/user/<uid>` available. Otherwise managed `ensure`/`repair` report
  `browser_service_unavailable` naming the user manager; nothing is started inside the application service as a fallback.
* Nothing root-owned is needed for new managed browsers: the application service runs as the configured application user and creates them itself, and the
  application unit itself is unchanged.
