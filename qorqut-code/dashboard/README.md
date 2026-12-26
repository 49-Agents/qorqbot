# Qorqut dashboard

The owner dashboard for the Qorqut agent platform. It is a component of the
Qorqut host, not an independent production server: the host service
(`qorqut.service`, from `qorqut-code/app`) serves these static assets and the
authenticated HTTP MCP endpoint from one process. Agents run as managed
sessions by default. Terminals are a legacy option for the whole installation,
chosen in Settings, and are offered only where `tmux` is installed; the dashboard
then shows each agent's Terminal beside its Chat, and a Terminal button beside the
Settings gear opens the owner's own Workspace shell.
`start.sh` launches that service; `server.py` is only a thin entry point that
forwards its arguments to it. There is no project-chat subprocess, CLI domain
bridge, per-agent MCP server or arbitrary command runner.

The v1.3 dashboard has no Marketing, Accounting, Products, Subscriptions,
Milestones/Research, Personal Context, daily-report or fixed-department views,
menus, routes or styles. Mail has no dashboard screen; it is handled in chat and the browser. Project notes are one ordinary list
sent with an explicit `target_project_id`.

Installation is documented in the host's existing
[`docs/INSTALLATION.md`](../docs/INSTALLATION.md) (`qorqut-code/docs/INSTALLATION.md`).
Nothing in this component installs, deploys or restarts a service.

## Layout

| Path | Contents |
|---|---|
| `index.html`, `file-viewer.html`, `tables-view.html` | Entry pages: the shell, the standalone file reader and the read-only table page. |
| `js/`, `css/`, `app.css` | Static modules and styles. There is no frontend build step. |
| `server.py` | Thin entry point: imports the installed host's `qorqut.service.main` and forwards its arguments. It never looks for a sibling host checkout and holds no service, configuration or write logic. |
| `pty_broker.py` | Terminals mode only: the tmux shells behind the agents' Terminal view and the owner's Workspace shell (needs `tmux` on the computer; unused in managed mode). |
| `start.sh`, `.env.dashboard.example` | Launcher and its machine config (see [Setup and lifecycle](#setup-and-lifecycle)). |
| `docs/` | Component contracts (see [Documents](#documents)). |
| `tests/` | Node browser fixtures and Python launcher/broker tests. |
| `tools/` | Perf measurement, icon catalog and the Guacamole click-focus extension. |
| `icons/` | The icon assets. |

## Signoff proposal previews

Signoff details in Chat, the drawer, Focus and email review show the frozen
proposal before the decision buttons. WhatsApp shows the recipient name (or phone number)
and exact message; account email shows recipients, subject, body, attachment names
and saved source content. Other internal changes show labelled before/after values
with a disclosure for additional fields and full text. Sensitive fields are hidden
recursively; bookkeeping metadata and duplicate queue payloads are omitted.
Missing required message content prevents approval. Closed list cards offer Review
to open the prepared detail before Approve becomes available. This reads existing
preview data without fetching providers or changing decision bindings. Message
text stays fully expanded. Technical chat/message IDs are omitted.

In Chat and record threads a Signoff is one row (`sgChatMount`): the icon its
Focus chip wears, its title, its state ("Waiting" while pending, then the outcome
wording such as Applied, Rejected, Answered or Done) with the last saved change as
a relative age (`updated_at` with decision/creation fallbacks), and a chevron. The
row is a button with no content, editor, note or decision; a click, Enter or Space
opens the Signoff in Focus, where it is read, edited and answered. A row waiting
on the owner has an accent edge; decided rows are quieter. A nearby row rereads
its Signoff, so it follows decisions made elsewhere. Showing the row is never an
owner read. Drawer and Focus layouts are unchanged.
Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k signoff-chat-reference.test.js`.

The Focus toolbar keeps Browser/Desktop fixed on the left and shows pending
Signoffs in a scrolling row on the right. Each opens the existing review window;
only a decision removes it. Browser, Desktop and Viewbox open inside the board below
that row, filling its height under the same Close at the right, and the toolbar switches
between them; a surface carries no browser-versus-desktop switch or reconnect of its
own. Viewbox links still open their existing Focus detail.
Check: `node tests/test_focus_signoff_queue_browser.js`.

A read-and-acknowledge Signoff (`input.kind: acknowledge`) is something for the owner's
attention, not a decision. The Signoffs view lists these in their own **For your attention** group below the
decisions, renders the text as Markdown, and shows one **Acknowledge** button with no
answer field. Below it the card mounts the Signoff's private conversation with
Ordubashy as a comment box; commenting and acknowledging are independent. An inline
card in Chat or a record shows the button only, since a conversation is already
beside it. These items are left out of the Signoffs count; the tab shows an outlined
to-read count only when no decision is waiting. Their Focus chips show an eye, read "Attention" and
come after the decisions, and their notification is titled "For your attention".
Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k signoff-acknowledge.test.js`.

## Setup and lifecycle

Copy `.env.dashboard.example` to `.env.dashboard` (gitignored) and fill it in.
`start.sh` reads `INTERPRETER`, `WORKSPACE`, `INSTANCE_ROOT`, `COMPONENT_APP`,
`COMPONENT_DASHBOARD`, plus optional
`COMPONENT_OPERATIONS_ENGINE`, `COMPONENT_CONTEXT_ENGINE` and `COMPONENT_ROLES`.
Every selection is an absolute, normalized path; nothing is discovered. It
forwards them as `--workspace`, `--instance-root` and `--component NAME=PATH` to
`python -I -m qorqut.service`.

```sh
./start.sh argv        # print the command without starting anything
```

Dashboard state lives under `QORQUT_DASH_STATE`, else
`.state` beside `start.sh`. Terminals mode keeps its tmux configuration under
`QORQUT_DASH_STATE`, else `$XDG_STATE_HOME/qorqut/terminals`. The default private origin is
`http://127.0.0.1:1049`; a host behind another address lists explicit origins in
`QORQUT_SERVICE_ORIGINS` (for example `http://qorqut.example:1071`).

`start.sh foreground` execs the app in the same PID with explicit external
`QORQUT_DASH_CONF`, `QORQUT_DASH_STATE` and either `QORQUT_DASH_LAUNCHER` or
`QORQUT_DASH_PYTHON` (or `INTERPRETER` in the config); `QORQUT_DASH_WORKSPACE`
overrides `WORKSPACE`. The instance root and component locations come from the
config. The legacy stop command reports a graceful-shutdown timeout instead of
using `kill -9`. Focused check:
`python3 -m pytest -q tests/test_foreground_launcher.py`. The installation and
rollback contract is in the host's [`docs/INSTALLATION.md`](../docs/INSTALLATION.md), not in this source.

## Shell and navigation

- **The start.** `js/start.js` is the first script. Before the other scripts and the styles load it asks
  `GET /api/root/start` for what the page reads at its start: a stream with one line per part, each the answer of an
  ordinary route. `api(path)` takes the part that stands for its path; the due reminders are taken by name. A part is
  good for 3 seconds after it arrived and until a change that can show in it: `KINDS` names the kinds of each part, a part
  without them is void after every change, and a write of this page counts for the kinds that its name tells
  (`API_WRITES` in `js/core.js`), else for all. The stream goes on for the other parts. Without a part (an older
  server, a broken stream), or when it is not there 1.5 seconds after it was asked for, the reader sends its own request.
  An embedded pane starts no stream. What nobody sees at first (`pageStart.later`: backup notices, the update check,
  the calendar list, browser surfaces, workspace types, notes that are not on the screen) waits for the first content
  and an idle moment, at the latest 2 seconds. Check: `node --test qorqut-code/dashboard/tests/start.test.js`.
- **No Todo tab.** The agent workspace has no Todo board for any agent; the owner keeps
  todos as "-" lines in the Focus notes (the feather left of Browser in Focus returns to them). A saved
  or linked `attentionBoard` view opens Focus, and task links open the task record in
  Focus. The server's todo operations are unchanged for agents.
  Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k todo-tab-removed.test.js` and `-k task-focus-routing.test.js`.
- **Chat sessions.** The top strip of the chat input shows Ordubashy's sessions.
  Click the strip or use its button to expand or collapse the list. Running and
  queued sessions appear before ended and crashed sessions, newest first within each
  group. A session title opens its conversation in the existing read-only Chat view;
  Back returns to the main conversation and its draft. Working dots remain tied to
  the main chat. Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k chat-focus.test.js` (requires Playwright Chromium).
- **Watcher.** The Watcher is a fixed first row of that strip. The row says whether it is
  running, when it runs next, that it is starting soon or that it is off. It opens read-only,
  like a session. A **Turn on** button shows there when the Watcher is stopped. On a phone it
  is the "Watcher" line in the Screens list.
- **No main menu.** A plain visit opens Global → Agents with Ordubashy on screen.
  Other saved pages reopen, and an explicit URL wins over them. The Settings gear is at
  the top right, or top left on a phone. A page such as Settings offers one **Back to
  agents** action. While another agent or the shell is on screen, **Back to Ordubashy**
  returns.
- **What waits, seen from anywhere.** The Focus tab, and on a phone the Screens
  button, carry the number of Signoffs and due reminders waiting for the owner, red when
  one of them blocks work (`js/waiting-mark.js`, read at most once a minute while the page is visible).
  On the Screens side of a phone, a dot on the Chat button says that the agent whose chat
  it shows has replied (`js/reply-notifications.js`).
- **Phone.** A narrow window shows either **Chat** or **Screens** (`js/phone-workspace.js`).
  On the Screens side the button at the left lists the pane's views, then "Watcher" and
  "Settings".
- **Global and projects.** The workspace selector keeps **Global** above the
  projects. Global has no selected project and
  keeps the personal task drawer. Global pages use `#/global/<page>` with refresh
  and history support, and the shell works with no registered projects. Project
  entries can be dragged into a custom order, saved by stable id in browser local
  storage.
- **Projects.** The dashboard has no project-creation control and never calls
  `project_create`: with zero projects it says "No projects yet. Ask Ordubashy
  to create one." Checks:
  `tests/test_project_creation_absent_browser.js`,
  `tests/test_agent_pane_destinations_browser.js`.
- **Archive and restore.** Applied project-archive Signoffs refresh the workspace
  menu while preserving the Global review panel; Settings > Projects lists
  archived projects with Restore (`GET /api/root/projects/archived`,
  `POST /api/root/project-restore`).
- **Global agents.** `/api/root/agents` lists Ordubashy, the Learning Applier and the
  Watcher. Ordubashy is the agent on screen. The Learning Applier opens only from a direct
  link (`?agent=<id>`, an old Context link or a change link in Chat). A link to the
  Watcher opens its session view. A link to an agent that is no longer active says "This
  agent is no longer active. Its history is kept."
- **Testing mode.** Global Settings has one owner-wide Testing mode switch, off by
  default, stored per owner in the runtime's dashboard preferences and read/written
  through `GET|POST /api/root/testing-mode`. While it is off, a link to Overseer
  shows one restrained centered availability state instead of mounting its chat or
  agent pane. Saved pins and other preferences are untouched, and a
  failed or unknown preference read stays closed. Turning it back on restores the
  normal Overseer view without stopping any backend session. It also gates six views of Ordubashy's
  pane: Timeline, Journal, Files, Explorer, Expert agents and Agentic layer (`AGPAD_TESTING_VIEWS` in
  `js/agentpane.js`); only the screens are hidden, so expert sessions keep running.
- **Agent-pane views.** Coming back to an agent, or reloading, opens the tab left there;
  a new visit opens the agent's first tab, and a link that names a view always wins.
  Search text, open folders and scroll position of Work, Explorer and Files stay while
  the page is open. Context is the Learning Applier's first tab (graph and
  object details, People, Learning, Filed context, source editing and Upload);
  Tables, Calendar, Costs and Charts are shared-drawer tabs. Old `#/global/context`,
  `/learning`, `#/global/tables` and `#/global/calendar` URLs translate to the
  owning tab or drawer view, and the retired Ideas and Fleet routes fall back to the
  generic default view.
- **Shared drawer** (`js/overview-drawer.js`, tab list in `js/tasks.js`). Notes,
  Tasks, Signoffs, Uploads, Routines, Calendar, Charts, Costs, Tables and Activity.
  Calendar, Charts, Costs and Tables are not agent-pane views and are absent from
  embedded panes. `?drawer=calendar|charts|costs|tables` is kept with
  `replaceState`, and Tables takes `table_scope`, `table_id` and
  `table_mode`; an unknown scope or mode shows an unavailable state. Switching
  tab or scope runs the Tables frame's save/discard guard first. Check:
  `tests/test_overview_drawer_browser.js`.
- **Global Routines and Signoffs** read root-scoped routine and `/api/root/signoffs`
  records, refresh every 12 seconds while open and use the same review cards as
  project Signoffs. Routines (script schedules) are read-only here: they take registered program ids and typed arguments,
  never shell strings, and are managed through the `schedules_*` tools. Check: `node tests/test_global_routines_browser.js`.

## Focus, attention and conversations

Focus is the first tab of Ordubashy's pane. Below the launcher row it is the owner's
own notes (`js/focus-text.js`), saved per agent pane through
`/root/agents/<id>/focus-layout` with revision checks. The text surface is the Journal's
lines editor (`js/lines-editor.js`, shared by both): "-" starts a task line with the
Journal's status ball (`js/status-ball.js`, `css/status-ball.css`), and the statuses are saved
with the text. Until the owner saves anything it shows "Your notes here"; after that it
keeps exactly what they left, even empty. No agent
reads or writes the notes, and agents cannot place anything on Focus. Check:
`python3 qorqut-code/tools/run_tests.py --suite dashboard -k focus-notes.test.js`.

- A thread opens in the Chat area on the left, under a header with "‹ Chat" and the
  thread's title; the record's details fill the board on the right, under the launcher
  row, with Close at the right end of its header. "‹ Chat" or Close hands the left side back to the main Chat,
  draft and all. The record-type icon tab shows that record's full-width dashboard, Back
  restores a prior record's tab and edits, and Escape closes. Where Focus runs without
  that Chat area beside it, threads stay in the board. Thread messages render like the
  main Chat: no box, no avatars, the same size, and sender names only when more than one
  agent replied. Task threads take attached files.
  Reads and sends use `owner_conversation_get`, `owner_conversation_send` and
  `owner_conversation_mark_read`; only a visible Chat selection/load through the latest
  sequence acknowledges it. Source-keyed drafts survive closing and reopening the record. See
  [the record workspace](docs/RECORD-WORKSPACE.md). Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k chat-takeover.test.js`.
- Focus's top area is one row: Notes, Browser and Desktop (and Calendar while a calendar is connected,
  see [Calendar](#calendar)), a thin divider that shows only while the queue does, then the attention queue (pending Signoffs, due reminders, calendar events and recovery
  actions, `/root/attention-queue`), which scrolls sideways when it does not fit. Check:
  `python3 qorqut-code/tools/run_tests.py --suite dashboard -k focus-strip-row.test.js`. Reply
  notifications poll `/root/reply-notifications` every 10 seconds while visible and
  every 30 seconds hidden. Checks: `tests/test_attention_queue_browser.js`,
  `tests/test_owner_attention_browser.js`, `tests/test_reply_notifications_browser.js`.
  The shared refresh rule is in [dashboard refresh coalescing](docs/PERFORMANCE_REFRESH.md).
- Calendar events join the attention strip beside due reminders: a timed event appears one
  hour before it starts (an all-day event at the start of its day) and stays, past or not,
  until the owner right-clicks it away. Discards are saved per owner on the server
  (`POST /root/attention-queue` with `discarded`, kept 30 days) and never touch the provider
  event. The browser reads a window from seven days back to two hours ahead (see
  [Calendar](#calendar)). Check: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k calendar-attention.test.js`.
- Task state circles update optimistically (a dashed outline marks saving), serialize
  per task and reconcile on failure. Check: `node tests/test_task_state.js`.
- Story and Email Task types show an icon in place of the state ball, with no
  Status editor. Existing Email Tasks show a historical email reference instead of
  fetching the conversation, and Email cannot be chosen as a new Task type. The
  **Link task** picker adds clickable chips to Tasks and Stories. Story, Customer and
  Email Tasks share the record dashboards in `js/record-panel.js` (Story reads as
  paragraphs with inline Edit/Save). Other routes keep their optional left-side panel;
  Focus uses the shared full-width workspace. Task/Global Task dashboards embed
  the existing editor without a nested conversation, and every child/linked/related record
  navigates the same pane (header, Chat source and Back stay on that record). Dirty
  dashboards use one Save/Discard guard for Close, Back, stack eviction and a fresh root
  selection; failed saves keep their retry UI. A Project dashboard lists every inventory
  section, filters Closed/Archived separately, revalidates the visible section, links/
  unlinks only explicit associations.
  Canonical Action/document/table readers and Project per-family envelopes stay in the
  pane. Reminders open as a safe text/schedule/state reader; automation items are routines
  whose runs page through the scoped `schedules_history` (`runs: true`), with job detail only through
  `jobs_get`. A typed Project chat reference keeps its chip and adds an Open Project
  action. Checks:
  `tests/test_global_tasks_browser.js`, `tests/test_project_tasks_browser.js`,
  `tests/test_task_links_browser.js`, `tests/test_record_panels_browser.js`,
  `tests/test_record_panels_focus_browser.js`.
- Task snoozing (Active/Snoozed/All), assignees and dependencies use
  anchored popovers. Check: `node tests/test_task_controls_browser.js`.

### Chat

Every Chat surface renders through `js/chat-view.js` with `css/chat-view.css`
(`mountChatView`); the interface is in
[the shared Chat view contract](docs/SHARED-CHAT-VIEW-CONTRACT.md). Global agents use
the persistent native Chat (`js/global-chat.js`) over
`/api/root/agents/<agent_id>/chat`; the DTO contract is in `qorqut-code`
`docs/v1.2/NATIVE_CHAT_DTO.md`.

- The composer grows to 200px, accepts clipboard images and files (Ctrl/Cmd+V),
  drag and drop or the link button (up to ten files, 25 MB each), copies each
  into the agent's `downloads/` area and sends the local-file reference.
- Only two things from an agent are conversation messages: the reply that ends a
  turn and a card's message. Text an agent writes mid-work (before a tool call) is
  not drawn; while the agent works, the newest such line shows after the step in
  the activity line, as one clipped line with the whole text in its tooltip. Testing
  mode draws the mid-work lines in the conversation, as it does inbox nudges. A
  conversation of which nothing is drawn reads older pages until something is.
- `request_user_input(message, references)` appears as an agent message with typed
  references: a Signoff row that opens Focus, a browser-desktop frame or a link.
- Messages show their original stored time in the browser's time zone; "Load older"
  follows the chronological history cursor. Telegram relays render as a compact
  disclosure. Attachment chips open an in-chat preview only on click.
- `js/safe-links.js` renders `[label](https://…)`, `/files/view?…` and
  `/tables/view?…` links, absolute file paths under a `projects/` directory and bare
  `http(s)` URLs; everything else stays escaped and links open in a new tab. Any
  page that loads `conversation.js` must also load it.

Checks: `tests/test_global_chat_browser.js`, `tests/test_chat_view_browser.js`,
`tests/test_chat_parity_browser.js`, `node tests/test_safe_links.js`.

Hold Tab and press O to jump to Ordubashy (not while typing or with a dialog open).
Tab and Shift+Tab only move between controls.

## Agent pane workspaces

The pane's view list is a client-side registry keyed by the host's
`workspace_types` read: each type declares its supported roles, renderer and
presentation actions, and the pane derives its views from the selected agent's role.
Renderers register with `window.registerWorkspaceRenderer(name, {mount, tick?,
dispose?, leading?, views:{key:{label,icon}}})`; duplicate names and malformed
definitions throw. Core registers the `focus_board` renderer (Focus, first tab). The
built-in Focus declaration, which supports the `ordubashy` role,
is only a fallback for the time before a server declaration is available (the
best-effort `workspace_types` read is pending, unavailable or malformed). Once the
server returns a list of types, that declaration replaces the fallback entirely,
including an explicit empty list or a declaration that excludes a role. After that, a
view exists for an agent only when the server declares its type for the agent's role;
a declared type with no renderer or an unsupported role shows an explicit
unsupported-workspace panel.

Optional extensions add renderers through the owner-only `GET /api/root/extensions`
manifest (`{extensions:[{id, assets:{scripts, styles}}]}`). Each asset must be a
same-origin `/extensions/<id>/assets/<file>.js|.css` path of that extension and is
loaded once; a failed or malformed entry leaves its workspace unsupported. A server
without the endpoint, or with an empty list, is core-only and loads nothing.

The built-in `record_lists` renderer (`js/record-lists.js`, `css/record-lists.css`)
draws a pane tab an extension declares in its manifest (`workspace`,
[EXTENSION-CONTRACT](../docs/EXTENSION-CONTRACT.md) section 6), so the extension ships
no asset of its own for it. Its type key is `ext_` and the extension's id (a
namespace the pane's own view keys cannot take), its tab wears the workspace's `name`
and the icon of its first list, it is offered while the extension is ready and on for
the agent's role, and it carries the declared `lists`. The tab copies
the Focus row's launchers (one per list, the first selected), then reads the selected
list's `record_types` through the owner-only `tasks_records_list` read, grouped by
project, with a Story's children nested under it, a "Show closed" toggle and an "Open
file" button for a record whose `fields.file` is a path. The Focus row's signoff queue
is mounted above the lists, filtered to the pending signoffs whose source is a record in
any of the tab's lists. With no extension declaring a workspace, nothing in the pane
changes.

### Viewbox

Every registered agent's pane has a Viewbox tab (`js/agent-viewbox.js`,
`css/agent-viewbox.css`) right after Focus: the agent's latest 30 placed links, newest
first, in a resizable same-pane frame with Back, Fit and Open in new tab. For an agent
with Focus, the launcher row opens the same Viewbox inside the board. It reads the
owner-only `GET /api/root/agents/<id>/viewbox` on mount and on the visible-pane
cadence. Only exact same-origin `/files/view` and `/tables/view` are framed
unsandboxed; every other URL is sandboxed. `tables-view.html` is the minimal read-only
owner table page. Checks: `tests/test_agent_viewbox_browser.js` (stub API) and
`tests/test_agent_viewbox_real_browser.js` (isolated service).

### Other agent tabs

- **Agent status** keeps session state and declared work, with Claude and OpenAI
  provider marks, and polls while visible. Cards expand to checkpoint, blocker and
  observation details without inferring task state. Provider SVG marks are from Simple
  Icons v14 (CC0); brand rights remain with their respective owners. Check:
  `tests/test_current_work_cards_browser.js`.
- **Browser and Desktop** show the agent's browser surfaces
  (`GET /root/agents/<uuid>/browser-surfaces`).
  Ordubashy's Desktop uses its explicit binding, else the validated
  `DESKTOP_CONTROL_URL`; leaving the tab disconnects the frame. A fixed 1920×1080
  display appends `qorqut_width` and `qorqut_height` query parameters, which the
  dashboard strips before navigation; the Guacamole connection must use the same size
  with dynamic `display-update` resizing disabled (remove `resize-method`). The
  [Guacamole click-focus extension](tools/guacamole-click-focus/README.md) restores
  focus to the iframe and adds a clipboard button.
- **Inbox** shows a green dot while the watcher holds a valid lease. Check:
  `tests/test_agent_inbox_browser.js`.

## Timelines

`js/agent-work.js` is the Work tab in Ordubashy's pane, just before the Explorer: the active work (Tasks and Stories, plus Routines) in one view, for all projects or for one (the project picker beside the search field), grouped by status, as a List or a Board (the switch at the right). "New task" opens the Task or Project-task form and comes back to Work when it closes; a row's circle opens the Task page's status menu and changes the status there. Moving work shows under Needs your input, Working, Blocked and Open; waiting or snoozed work sits in one folded group, then come Routines, and last a folded Finished group, read only when it is opened (25 a scope, "Show more" for the rest). The open Tasks and the Routines of every scope shown come in one read, `GET /api/root/work` (`?project=` for one scope), and are painted together; a server without it is read scope by scope through `tasks_list` (100 a page) and then `/routines`. Customer and email records are left out. A row is its title with the project name, subtasks chip, due date and workers at the right; the status line is the row's tooltip, or a line under the title where there is no pointer. Search also finds subtasks by title and opens their parent. A Routine's row opens the read-only routine reader; Routines that could not be read say so, with Retry. The read is also made once when the start of the page has settled (`js/start.js`), and what was last read is kept for the page's life, so the tab paints at once on a later visit and then reads again quietly, as it does when a Task or Routine changes elsewhere (`onChange`, at most every five seconds, `agentFilesPaced` in `js/agent-files.js`). A row opens the record reader (`js/record-workspace.js`) in place of the list, paired with the Chat area as in the Explorer; closing it brings the list back and reads again quietly. `css/agent-work.css` holds its few own rules. Tests: `tests/agent-work.test.js`.

`js/agent-explorer.js` is the Explorer tab in Ordubashy's pane, after Journal and only in Testing mode: the operational layer as one read-only chart. Every Project, subproject and Story is a node under the one it belongs to, and Global stands beside them; `js/explorer-chart.js` holds what stands on the chart (`model`), where (`places`, `settle`) and the board that draws it (`board`). "Open now" leaves out what has no open work, "Everything" shows all of it, with the quiet parts faded. A click on a node drops down its Tasks: what needs the user first, then the rest, with what is put off under Later and finished ones under Done (a Story carries its own; a Project's are read when "Show finished" is pressed). A Task, or "Open project" and "Open story", opens the record reader (`js/record-workspace.js`) in place of the chart, paired with the Chat area as in Focus (`agpadPairedView` in `js/agentpane.js`, `agentWorkspacePairedCurrent` in `js/agent-workspace.js`); closing it brings the chart back where it was. Search looks through the Project, Story and open Task titles the chart was drawn from. Reading is one `tasks_list` per scope without `parent_id` (all unfinished Tasks, 100 a page, six scopes at a time); a scope that fails keeps what it showed, is tried again later and offers "Try again". When Tasks change the chart reads the scopes that changed again, at most every 20 seconds and not while a record is open. It is laid out for the pane it stands in until the user drags a node; from then on every node of that view keeps its place (`qorqut.explorer.chart` in localStorage), new ones get a free place under their parent, and "Tidy up" lays it out again. `css/agent-explorer.css` holds the styles. The file also carries `agentSplitMount`, the list divider that Settings and an Expert agent's work folder use. Tests: `tests/explorer-chart.test.js`, `tests/agent-explorer.test.js`.

A Task's page opens from one read, `GET /api/root/task-view` (`rwTaskView` in `js/record-workspace.js`): the Task, the first page of its timeline, its related records, the people it can be given to and, for a record type, the record types. A press on a row of the Work tab starts it. Each part is used once, by the first reader of that part; a part that failed, a change since the read began of a kind that can show on the page (`RW_VIEW_KINDS`) in the Task's project or without a project, and a server without the route all mean that the reader asks for itself, as every later refresh does; after a change the whole view is asked for once more first.

`js/timeline-panel.js` draws the owner's read-only view of an item's timeline. `timelineJournalMount` is the journal the record reader (`js/record-workspace.js`) shows as the Timeline tab of a Task or Project, the tab a record opens on: every entry, open question and closed question newest first in the look of the rail Timeline page (`css/agent-timeline.css`), removed entries struck through, the owner's quoted words behind the row's chevron; it reads `timeline_view` with `history: true, newest: true` each time the tab is shown (the first time the newest page is painted at once and the older ones join below it; a server that answers without `newest` is read to the end first), and a thread shows no timeline. Open questions for the owner are question Signoffs: the sign-off strip marks them with a question icon (`asks` on the queue row, `signoffIcon` in `js/attention-queue.js`), and `js/signoffs.js` draws them as a heading, one button per choice, a "Something else…" field and Send (`sgIsAsk`). All text goes through `timelineEsc`. Tests: `tests/timeline-panel.test.js`.

## Calendar

Global Calendar shows the owner's provider events together on an hourly
grid with Day, 3 days and Week views and a month navigator; overlapping events use
adjacent lanes and all-day events sit above the grid. The clock, day boundaries,
event details and edit fields use the app's `operational_timezone`, independent
of the browser timezone. All-day dates and existing recurrence timezones are preserved.
Basic create, edit, delete and invitation-response controls use the calendar tools.
Each event has an owner-only
**Personal status** (Pending, Completed, Cancelled or Rescheduled) at
`GET/POST /api/root/calendar-statuses`: revision-checked, shared by every Focus pane
and the drawer Calendar, never a provider change, and a recurring event's status
belongs to the clicked occurrence. Checks: `tests/test_calendar_browser.js` (needs the
host fixture) and
`PLAYWRIGHT_MODULE=/path/to/playwright node tests/test_agent_calendar_browser.js`.
Timezone regression checks: `python3 qorqut-code/tools/run_tests.py --suite dashboard -k calendar-timezone.test.js` and `-k calendar-focus.test.js`,
and `PLAYWRIGHT_MODULE=/path/to/playwright CHROME_PATH=/path/to/chrome python3 qorqut-code/tools/run_tests.py --suite dashboard -k calendar-timezone-browser.test.js`.

Until a calendar can be connected from the app, a new user never meets the Calendar as a dead end. Every way into it (the
Focus launcher, the pane's Calendar view, `?workspace=calendar` and old `#/global/calendar` links) exists only while the
calendar list (`calendar_calendars_list`) says `configured`; while that is unknown, failed or false there is none
(`calendarConnection` in `js/global-calendar.js`). The answer comes from the reads that already happen (the attention
strip's calendar read, opening the Calendar) plus one check when the first agent pane mounts; a link that arrives before
that check waits for it. The walkthrough has no Calendar step (progress saved there resumes at the hello). An empty Calendar
says only "No calendar connected yet."; the developer guide is linked there in Testing mode alone. Checks:
`python3 qorqut-code/tools/run_tests.py --suite dashboard -k testing-mode-views.test.js`, `-k calendar-focus.test.js` and `-k onboarding-plan.test.js`, and with
Chrome `-k focus-strip-row.test.js` and `-k calendar-timezone-browser.test.js`.

## Tasks and notes

- The task drawer shows open tasks assigned to the current human across authorized
  projects in Global, and only the selected project's tasks in a project workspace
  (`GET /api/me/tasks`). Tasks keep their project; details and edits always use the
  owning project. Check: `tests/test_personal_tasks_browser.js`.
- A table opens in Focus, where it can be searched, sorted and exported as CSV over all its
  rows. A tables link that names no table opens the list of all tables there
  (`docs/RECORD-WORKSPACE.md`).
- The Tables screen provides typed inline cell editing, search and sorting; row edits stay local
  drafts until Save, and column settings save separately. Topics is the only tag kind.
  Global → Tables reuses the view for Global general tables through
  `/root/operations/<op>` with an explicit `scope: "global"`. Checks:
  `tests/test_tables_browser.js`, `tests/test_global_tables_browser.js`.
- Notes combine free writing and dash items. Enter starts a block, Shift+Enter
  continues it. **Add to Context** submits a structured snapshot as one complete note;
  filed versions are never replaced silently. An open note keeps up to 200 undo
  snapshots (Ctrl/Cmd+Z, Ctrl/Cmd+Shift+Z or Y) and zooms 50–200% with
  Ctrl/Cmd+Plus/Minus. Checks: `tests/test_global_notes_browser.js`,
  `tests/test_project_notes_browser.js`, `tests/test_context_notes_filing_browser.js`.
- Journal's first load uses a quiet animated placeholder (static with reduced motion).
  Reopening the same scope paints the last successful in-memory list immediately and
  refreshes in the background; an unchanged response keeps the editor intact. Failed
  initial loads offer Retry, and failed refreshes retain the visible notes. Check:
  `PLAYWRIGHT_MODULE=/path/to/playwright python3 qorqut-code/tools/run_tests.py --suite dashboard -k journal-loading.test.js`.
- The completed-actions capture button and owner journal are Global-only.
- Stored email references (Focus cards, Context links, record panels, Signoff
  questions) show a historical-reference note and never call a mail endpoint.
  Signoff input forms remain generic.

## Context

The brain icon opens the Context graph (`js/context-brain.js`): families of records on
a canvas, a search that also looks in the text, and a card with the record's text, its
relationships and, when asked, its sources and history. It is read once; when Context
changes, a button offers the new version. The pages behind `#/global/context/…` are
Graph, People, Learning and Filed context. Learning review cards are queued per
browser, show saving feedback, say on the card what went wrong, and keep drafts when
confirmation fails. The Learning page separates factual review from a paginated,
read-only view of retained procedural records: the browser loads one bounded
inventory page at a time, reassembles an oversized detail page's byte stream with
the same evidence/history selection in bounded steps (a Keep loading button keeps a
partially read page, and a failed chunk is retried from its saved cursor), and then
follows each collection cursor, merging sources by (run, session) and history
events by event ID. Retained deltas have no decision, edit, work or reconciliation
controls. Checks: `node tests/test_learning.js`, `node tests/test_learning_history.js`,
and the real Chromium acceptance with every response intercepted:
`PLAYWRIGHT_MODULE=<node_modules/playwright> node tests/test_learning_history_browser.js`.

`js/context-brain.js` is the read-only Context graph in Ordubashy's pane. "Everything" is a map of every record and link, drawn by
`js/context-map.js` with the vendored force-graph; "Main" is a chart of the 20 most linked records on the Explorer's board
(`js/explorer-chart.js`). A click drops down what is known about a record: its text, the records linked to it and, when asked, its sources and
history (`js/context-published.js`). A search that no name matches looks in the records' text. Both views come from one
`context_overview` read, made again once a minute while the graph is on screen; the view and moved records are kept in the browser.

The published Context graph and People pages read canonical objects through
`context_home`, `context_find`, `context_object` and `context_expand`
(`js/context-published.js`). Only stored relationship records create graph edges, and a
missing page or expired cursor reports the read error instead of drawing a partial
graph. A refresh stages a candidate from the first page through the pages already
loaded and publishes only if the whole candidate validates; a transient failure keeps
the prior content. Operational relationships (`context_graph_get`, `relationships_list`)
are a separate store for Tasks and other records.

Contracts: [read UI](docs/CONTEXT-READ-UI.md), [source UI](docs/CONTEXT-SOURCE-UI.md),
[usage costs](docs/CONTEXT-USAGE-COSTS.md) and [People callers](docs/V1.2-PEOPLE-CALLERS.md).
Checks: `tests/test_context_published_browser.js`, `tests/test_context_source_browser.js`,
`tests/test_context_usage_costs_browser.js`, `node tests/test_ctxgraph.js`,
`tests/test_people_published_contract.js`.

## File viewer

`GET /files/view` (`file-viewer.html`, `js/file-viewer.js`, `css/file-viewer.css`) is a
standalone owner page for one file with no application shell, polling or edit controls.
`?path=<root-relative path>` shows the current file;
`?document_id=<uuid>&project_id=<uuid>` (omit `project_id` for Global) with optional
`&version=N` opens a registered document or one saved version, with paged history and
version compare. Markdown is rebuilt through an allowlist, CSV shows at most 200 rows and
50 columns, HTML is a sandboxed script-less frame and PNG, JPEG, GIF and WebP images use
the owner-only raster stream endpoint. Files over 2 MiB preview the first 2 MiB with the
full Download. Only the exact `/files/view` page may be framed, same-origin. Reads use the
owner-only `/api/root/files/*` routes. Checks: `tests/test_file_viewer_browser.js`
(isolated service, synthetic files) and `node tests/test_safe_links.js`.

## Tests

The Node `--test` files run through the repository's test runner, invoked from the
repository root; the per-feature `Check:` commands in this document are that runner's
dashboard suite with a `-k` file filter (see [Running tests](../README.md#running-tests)):

```sh
python3 qorqut-code/tools/run_tests.py --suite dashboard
python3 qorqut-code/tools/run_tests.py --suite dashboard -k calendar-timezone.test.js
```

Plain-script browser fixtures are run directly, from this directory, with the host's
`app` checkout and an interpreter that has the pinned Operations and Context engines
installed:

```sh
QORQUT_CORE_ROOT=/absolute/path/to/qorqut-code/app \
QORQUT_TEST_ROLE_ROOT=/absolute/path/to/qorqut-agentic/src/qorqut_agentic/resources/defaults \
TEST_PYTHON=/absolute/path/to/python \
  node tests/<file>.js

python3 -m pytest -q tests/test_foreground_launcher.py
```

Browser fixtures use real assets with synthetic API responses and never launch Claude. They need Playwright with Chromium: set `PLAYWRIGHT_MODULE` (or
`NODE_PATH`) and, for an existing browser, `PLAYWRIGHT_CHROMIUM_EXECUTABLE` (the Global
task check uses `CHROMIUM_PATH`). Plain Node checks need no browser, for example
`node tests/test_learning.js`, `tests/test_task_state.js`,
`tests/test_safe_links.js` and `tests/test_san_juan_time.js`. Several legacy host tests
need modules that have moved to the separate Operations engine; run only the focused
fixture that matches the change.

`tests/perf_browser_synthetic.js` is a synthetic Playwright timing check against the
isolated fixture; it never targets a running installation.
`tools/agent-icons/build_catalog.js` builds
`docs/agent-icon-catalog.html` ([icons](docs/qorqbot-agent-icons.md),
[brand](docs/qorqbot-brand.md)).

## Documents

- [Host references](docs/HOST-REFERENCES.md): the host contracts this dashboard pairs with.
- [Shared Chat view contract](docs/SHARED-CHAT-VIEW-CONTRACT.md)
- [Context read UI](docs/CONTEXT-READ-UI.md), [source UI](docs/CONTEXT-SOURCE-UI.md),
  [usage costs](docs/CONTEXT-USAGE-COSTS.md)
- [People callers](docs/V1.2-PEOPLE-CALLERS.md)
- [Dashboard refresh coalescing](docs/PERFORMANCE_REFRESH.md)

Pending WhatsApp Signoffs support click-to-edit message text in Chat references and
the review modal. Save prepares a new owner-attributed proposal with the recipient
unchanged; approval is separate. Original references follow owner revisions, and
Details keeps a link to the previous message. Drafts survive refresh and failed saves;
uncertain saves retry their original idempotency key.
Check: `node tests/test_signoff_message_edit_browser.js`.

Email Signoffs also support clicking directly on the subject or body to edit. Private-account and project sends, replies and forwards retain their original recipients, sender, attachments and source context. Saving creates a new owner-attributed pending proposal; approval remains separate. Email text follows the existing 998-character subject and 50,000-character body limits.

Focused browser checks: `PLAYWRIGHT_MODULE=/path/to/playwright node tests/test_signoff_email_edit_browser.js` and the same command with `EMAIL_EDIT_PROJECT=1`.
