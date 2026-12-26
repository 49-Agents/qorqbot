# Managed agent sessions

By default every agent, Ordubashy and each worker, runs as a managed session.
Qorqbot starts the session itself. In this mode there is no terminal, no tmux, no
agent shell and no folder-trust step, and nobody types `claude` or `codex`
anywhere. The owner talks to an agent in Chat. An installation can instead run
all its agents in terminals; see [Terminals (legacy)](#terminals-legacy). The
rest of this document describes managed sessions.

Code: `app/qorqut/managed_runtime/`. Paths below are relative to
`qorqut-code/app/qorqut/` unless they say otherwise.

## Process model

One detached host process runs per open session
(`python -m qorqut.managed_runtime.host --state <folder>`, `managed_runtime/host.py`).
The host owns three things: a driver that runs a headless client, a control
socket, and an event log. Because the host is detached, a service restart or a
release does not end a running turn.

- The service never drives a client directly. `managed_runtime/manager.py`
  (`ManagedRuntime`) finds hosts, checks them and sends them operations.
- Every input still goes through the input arbiter (`native_chat/arbiter.py`).
  The managed adapter in `native_chat/adapters.py` hands the text to the host.
- `managed_runtime/launcher.py` starts the host. On a Linux service install it
  uses a transient `systemd-run --user` unit (named `qorqut-managed-...`), so the
  host is outside the service's cgroup. A folder install and macOS use a plain
  detached process (`start_new_session`).
  A service unit that sees its instance through a private bind mount
  (`BindPaths=`) is the exception: its host also starts detached, inside the
  service's mount namespace, because a user unit would not see the agent's
  folder there. Such a host survives a service restart only when the unit has
  `KillMode=process`; otherwise it ends with the service and the session opens
  again at the next input.
- The host gets a small allow-listed environment. The agent's own environment,
  with its secrets, travels only in a private `launch.json` that the host reads
  and deletes at once. It never appears in a command line.
- The client runs with the owner's own `HOME` and `PATH`, and with the client
  folders the launcher chose (`native_launch.client_homes`), the same way for
  Claude Code (`CLAUDE_CONFIG_DIR`) and Codex (`CODEX_HOME`). An installation
  set up from this version on has its own two folders, `instance/home/claude`
  and `instance/home/codex`: its own sign-in for each client, and none of the
  instructions, skills, commands, hooks, MCP servers, memory or settings the
  owner keeps for their own use of the client. An installation set up earlier
  has no `instance/config/own-client-homes` marker and keeps the owner's own
  folders. A folder named in the environment Qorqbot is started from wins in
  both cases. On a folder or Mac installation the service itself has a private
  `HOME`; the launcher records what the client must get
  (`QORQUT_NATIVE_USER_ENV`), and the manager gives the client those values,
  unset ones included (`agent_cli_launch.owner_variables`). The setup screen's
  sign-in check and the sign-in button use the same environment, so all three
  read one sign-in. This matters on macOS, where Claude Code names its Keychain
  item after an explicit `CLAUDE_CONFIG_DIR`, so Qorqbot's own folder is also a
  Keychain item of its own. What the owner set in Settings still wins.
- Each client's own memory is off in every session: Claude Code by environment
  variable and launch setting, Codex by `-c features.memories=false`
  (`clients.launch_environment`, `clients.always_arguments`).
- The client's `PATH` is the programs a self-contained installation ships
  (`runtime/native/bin`: git and the browser tool), then the folders the
  session names, then the owner's own search path
  (`agent_cli_launch.session_path`). On a Mac without Apple's developer tools
  the computer's own `git` only opens the system's install prompt, so the
  shipped one has to come first.

### State folder

Each agent has `<instance>/operations/.runtime/managed-agents/<agent_id>/`
(mode 0700):

| File | Meaning |
|---|---|
| `host.lock` | Held with `flock` for the host's whole life. A second host exits with 75. |
| `host.json` | The host's public record: pid, identity, state, session id, transcript path, client pid, client, exit reason. |
| `token`, `control.sock` | Control token and socket (both 0600). A short path elsewhere is used when this one would be too long. |
| `events.jsonl` | Bounded event log with a counter. |
| `sent.jsonl` | Ledger of message ids the host accepted, and ids it refused for good ("fenced"). |
| `host.log` | Host diagnostics. It holds no token, environment value or message text. |
| `launch.json` | Exists only for an instant at start. |
| `options.json` | The agent's client, model and effort (see Launch options). |

### Finding a host again

After a service restart the manager spawns nothing. It scans the folders and
counts a host as running only when all of these hold: its lock is held, its
process identity and command line match `host.json`, the socket peer is that
process, and `hello` with the token returns the same agent and installation.
Anything else is "absent" or "unverified". Nothing is ever killed by name or
port.

### Control protocol

Newline-delimited JSON over the Unix socket (`managed_runtime/protocol.py`).
Every request carries the token, and the host checks the peer's user id.
Operations: `hello`, `status`, `send`, `lookup`, `interrupt`, `answer`,
`command` (`compact`, `model`), `close` (`graceful` or `now`) and `events`.
`status` is state: phase (`starting`, `idle`, `working`, `blocked`, `closing`),
activity, pending questions, the last turn and `usage`, what the context holds
(`{tokens, window, at}`, see [Compaction](COMPACTION.md)). A client that lost an answer to
`send` asks `lookup` with the message id. If the host never saw it, the id is
fenced so a late copy is not typed.

## Drivers

The host picks a driver from the launch spec. Both offer the same interface
(`start`, `send`, `interrupt`, `answer`, `close`) and the same events.

- **Claude Code:** `managed_runtime/claude_driver.py` runs `claude -p` with
  stream-json input and output. Every message carries a `human` origin and an id,
  so mid-turn messages show up in the transcript. A prompt that a hook blocks is
  reported as `prompt_blocked`.
- **Codex:** `managed_runtime/codex_driver.py` runs `codex app-server` over stdio
  (JSON-RPC). It starts or resumes one thread. A message sent mid-turn steers
  the running turn. Its internal `compact` and `model` operations are real
  app-server calls (`thread/compact/start`, `thread/settings/update`), not typed
  text. The owner's Chat `/compact` uses Qorqbot's handoff flow
  ([Compaction](COMPACTION.md)) and is never sent to the driver's `compact`
  operation.
  The driver passes the prepared `.codex/config.toml` and hooks itself, and
  refuses to run if Codex does not enforce the prepared permissions.

`managed_runtime/clients.py` is the one table of what differs between the two:
driver, settings file, how effort levels are written, and how the client's own compaction is kept
out of the way when Qorqbot compacts the conversation itself (a variable for
Claude Code, a raised context window for Codex).

Pinned client versions (`app/tools/native_clis/package.json`): Claude Code
2.1.327 and Codex 0.170.0.

## On, off and asleep

- **Asleep:** no host runs for the agent (never started, idle close, service
  restart, crash).
- **Off:** `native_session_owners.desired_state` is `stopped`. The owner ended the
  session in Chat, or Ordubashy killed the worker.
- **On:** anything else.

A host closes its session after 15 idle minutes (`idle_seconds` 900). Idle means
no turn running, no pending question and no activity for that long. While
background commands or helpers run it waits an hour instead, because closing ends
them. A closed session is asleep, not off.

Background work whose end the client never heard of (it was closed for a
hand-over, a restart, the hour above or a stop) is named to the conversation that
goes on (`native_chat/background_left.py`), once.

### What opens a session

`native_chat/opener.py` is the one opener. Any input to an agent that is asleep
and on opens it: an owner Chat message or upload, a Telegram message, a
delegated task, a report, an agent message, a reminder, an inbox nudge, a
broadcast, an attention delivery and a direct ping. The owner's message is its
own first message. Every other source first sends a short wake notice
(`<qorqut-wake>`), then delivers its input through its own record, so an input is
delivered once.

An agent that is off is opened only by the owner writing to it (Chat or
Telegram, which also turns it on) or, for a worker, by Ordubashy's start or
restart. Idle close, a service restart and a crashed host never turn an agent
off.

At most four sessions start at the same time (`open_busy` beyond that; the
open is tried again). There is no limit on how many are open. One open runs per
agent at a time. Non-owner wakes are paced, and a failing open backs off. When
opens keep failing with `cli_unavailable`, `resume_failed`, `resume_unavailable`
or `driver_unavailable`, the failure is recorded and the next input tries again.

Qorqbot's own compaction replaces an agent's conversation through the same
opener (`replace`): close, then a fresh conversation, as one open. It is not an
input source and is not paced or counted. See [Compaction](COMPACTION.md).

### Resume

A new session resumes the agent's selected conversation. The host sends a session
no message of its own, fresh or resumed: the first message is the owner's message
or the wake notice that opened it (`SessionOpener`), delivered at once. If the conversation file is gone and
Qorqbot's archive holds what it said, the open fails with `resume_unavailable`;
the owner can choose "new conversation". A failed resume (`resume_failed`) never
silently starts a new conversation.

## Launch options

`<state folder>/options.json` holds `client` (`claude` or `codex`), `model` and
`effort` (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`), each optional.
The owner sets them in Settings > Agents, or with the model pill at the bottom left
of the agent's chat composer. The routes are
`GET/POST /api/root/agents/<id>/chat/options` (owner only).
`GET /api/root/agents/<id>/chat/models` lists the models the agent's client
reports and the effort levels of each model, asked from the client itself
(`app/qorqut/managed_runtime/model_catalog.py`: Claude Code's `initialize`
answer, Codex's `model/list`), kept for 30 minutes. Its `current` is the model
and effort the client uses when none is stored (Claude Code's `get_settings`
`applied`, and the effort it keeps per model). The pill always names the model
and effort in use, never "Default": with nothing stored, `current`'s; Codex's
listed default model at its default effort. Claude Code's "Default" alias is not
listed as a row of its own; picking the model Claude Code uses unchosen clears
the stored model.

- Without a stored client, the agent uses the client its profile names when that
  client is installed and signed in, else the other one. After the first
  successful open, the client used is stored, so the agent does not change
  client later.
- A client change through this route is refused with `session_open` while the
  session is open. Settings then asks, and "Restart on Codex" (or Claude Code)
  sends `POST /api/root/agents/<id>/chat/use-other-product`, which changes the
  client and restarts the session. A
  model or effort that is set also reaches an open session at once (the host's
  `model` command: Claude Code `set_model` and `apply_flag_settings`
  `effortLevel`, Codex `thread/settings/update`), so it applies from the next
  message; the reply's `applied` says whether it did. A cleared value applies at
  the next start.
- Claude Code receives `--model` and `--effort`. Codex receives model and effort
  together; a model without an effort gets `medium`.
- The executable is Qorqbot's own downloaded copy when selected, else the
  owner's copy (`app/qorqut/agent_cli_install.py`).

## Permissions

Permission requests never reach the owner. The host answers each one itself.
It allows when the agent's prepared settings say bypass
(`.qorqut/claude-launch-settings.json` with `defaultMode` `bypassPermissions`, or
Codex `default_permissions` `:danger-full-access`) and denies otherwise. Claude
Code also gets the prepared `permissions.allow` rules as `--allowedTools`,
because an untrusted folder would otherwise ignore them.

Questions an agent asks on purpose (Codex `item/tool/requestUserInput`; Claude
Code `AskUserQuestion` when a session has that tool) still reach the owner as
question cards. Prepared agents are denied `AskUserQuestion` in their launch
settings and ask through a question Signoff instead. MCP elicitation requests
are declined. The pending list in the host status holds questions only.

## Chat routes

All are owner only (`native_chat/http.py`): `messages` (opens the session when
none is open), `interrupt` (stop the running turn), `answer` (answer a
question), `close` (end the session and turn the agent off) and `options`.

## Shutdown and updates

- A service stop does not touch hosts.
- `python -m qorqut.managed_runtime.shutdown --instance-root <instance>` closes
  every host of one installation, ends one that will not close (by pid, after
  checking it is the recorded host) and removes stale files. The updater and the
  extension installer run it through `tools/distribution/native_launch.py`
  (`stop_managed_hosts`). Closed sessions open again at the next input.
  On an installation whose service sees its instance through a private bind
  mount, run the tool in the same view (the same `BindPaths=`): from outside it
  sees an empty folder, finds no agents and reports success without closing
  anything.
- In managed mode the updater refuses while an old tmux server of the
  installation still answers (`require_no_terminal_agents`). Run the cutover
  first. In Terminals mode it refuses while agent terminals run.

## Cutover of an older installation

An installation whose agents still run in tmux moves over with the service
stopped:

```
python -m qorqut.migration.managed_cutover inspect --instance-root <path>
python -m qorqut.migration.managed_cutover apply   --instance-root <path>
```

`inspect` changes nothing. For each agent with a client running in the
installation's own tmux server, `apply` records the client (decided from the
running process), conversation, model and effort in `options.json`, ends the
client with SIGTERM, checks it is gone, ends the agent's tmux session, and
removes the old shell files. `--only <agent id>` limits it to one agent,
`--wait-seconds` sets how long a running turn may finish, `--force` ends a
client that does not stop, and `--dry-run` reports without changing. Database
rows stay as history; the next input resumes the recorded conversation.
The tool goes agent by agent and is not all-or-nothing: if one agent is refused (for example a turn still running after
`--wait-seconds`), the agents handled before it stay ended, and the output says so; run it again to finish. Helpers a client
leaves behind (its MCP bridge, tools) are ended with it, by pid and start time. Codex's own background server (the app-server
daemon) is shared by every Codex window of the same Codex home, so the tool only reports it in `inspect` and in the apply record
and never ends it; it can be left running. Run it
with the same `CLAUDE_CONFIG_DIR`, `HOME` and `CODEX_HOME` the old clients had,
or the conversations are not found. It only touches the installation's own tmux
socket. It refuses on an installation set to Terminals (legacy); there, the
setting in Settings > Agents is the way back to managed sessions.

### Role and plugin packages of a release

After the instruction update and `python -m qorqut.migration.upgrade apply`, and before the service starts, run
`python -m qorqut.migration.package_adoption apply` with the service's own `--workspace`, `--instance-root`, `--component` and
`--extensions-config` arguments (`inspect` first shows the plan). An existing installation holds role and plugin packages in its
catalog and pins them in its agent profiles; the instruction update replaces the authored text, which agents read by package id,
but not those pins. Without this step the pinned manifest decides which tools and skills an agent has and the role version in an
agent's identity is the pinned one. The step publishes what the installation lacks, moves each pin forward only, and gives
Ordubashy the agent-control plugin when his profile has none; running it a second time changes nothing.

A role that you changed keeps your changes. The step compares your `role.yaml` with the shipped role it came from: tool rules,
skills and external connections that you changed stay, and the rest follows the release. The result is published under the next
free number above your role's and the release's. A tool, skill or connection that this release no longer has is left out. When
the shipped role yours came from is not known, the stricter of your rule and the release's rule counts for each tool. The
step's output names for each agent what was kept and what could not be kept (`summary` and `named`); the packaged app writes
the same lines to `.update-staging/carry-apply.log` and does not show them. The step also builds every active agent at its start and at its end. It fails with the
agent's name and the reason when one cannot be built at the end; an agent that could not be built at the start either, for a
reason outside its role, is only named, and its role and plugins stay as they were until the next update. Ordubashy is the
exception: when he cannot be built at the end or his change is refused, the step always stops and says why, and the packaged app
shows that sentence and puts the old version back. The sentence never quotes a setting or a text; the full reason is in the
step's output (`details`) and in `.update-staging/carry-apply.log`. When he was already broken before the update, repair that first. `qorqut-code/tools/shipped_roles.py --write` adds a changed `role.yaml` of the product to the
list of shipped roles; do this in the same commit as the role change.

The owner-note handling of acknowledged reports ships as one change: the owner-input skill and the inbox checkpoint text
(Ordubashy 1.97.0 and Learning Applier 1.32.0 carry the skill) together with `inbox_acknowledge`'s `note_refs` check. After
the adoption `apply`, verify the version pinned in each agent profile and read the acknowledgement rule back from the
instructions a resumed or fresh managed session was given. A pending event recorded before the upgrade is accepted when its
note is unambiguous; otherwise the refusal names `signoffs_notes_list` and the agent settles it with `reviewed_history`.
Rolling back to the earlier text keeps every pending note readable: the check lives in the service, the older instructions
simply never pass `note_refs`, so roll the service back with the instructions.

### A start command carried over

A start command written for an earlier version may still pass `--terminal-workspace` (or set `QORQUT_TERMINAL_WORKSPACE`). It
sets the root of the owner's Workspace shell, which exists in Terminals mode only; in managed mode it has no effect.

## Known limits

- A Codex agent with scoped (not full-access) permissions starts only when
  Codex's own sandbox helper can run. If it cannot, the session fails to start
  with Codex's message. Ubuntu 24.04 restricts the user namespaces that helper
  needs by default, so scoped Codex agents can fail there until the host allows
  them.
- On Linux the client is started so the kernel ends it with its host. macOS has
  no such facility; there only the identity-checked clean-up of the stale record
  ends a client left behind by a killed host.
- A recovery or backup window refuses while any host runs; the owner ends the
  sessions in Chat and tries again.

## Terminals (legacy)

An installation can run its agents in tmux terminals instead of managed sessions. It is one setting for the whole
installation, never per agent. Managed sessions are the default and the recommended choice, for new installations and for
every upgrade. The owner chooses under Settings > Agents > "How agents run": "Managed sessions (recommended)" or
"Terminals (legacy)". Only the owner can change it; no agent tool, operation or extension operation does.

- **The setting** is the file `<runtime>/managed-agents/runtime.json` (`qorqut/managed_runtime/mode.py`). A missing,
  unreadable or unrecognised file means managed. Ask through the module (`mode.is_terminal(paths)`) at call time and never
  cache the answer: the owner can switch while the service runs.
- **tmux** is not shipped. Terminals are offered only where a tmux that runs is on the service's `PATH`
  (`qorqut/terminal_support.py`, `availability()`).
- **Claude Code only.** Codex agents are not supported in terminals, and there is no per-agent choice.
- **What changes in Terminals mode.** Each agent runs the interactive client in its own tmux terminal, started with the
  same prepared settings file the managed client gets and the agent's stored model and effort. The dashboard shows a Terminal
  view beside Chat and the owner's own Workspace shell. Nothing starts an agent by itself: there is no idle close and no wake,
  so an agent that is not running in its terminal receives nothing until it is started; the owner starts and attaches it
  from the dashboard. The routes under `/api/root/terminal*`
  and `/api/root/workspace-terminal*` answer only in Terminals mode, and the managed opener refuses.
- **The owner's routes** are `GET /api/root/agents/runtime` (the mode, whether Terminals are available, the agents in a turn
  and the progress of a switch) and `POST /api/root/agents/runtime` with `{"mode": "managed" | "terminal", "force": bool}`.
  The switch is `native_chat/runtime_switch.py`. It is not a registered operation.
- **A switch**, in order: it checks its preconditions before touching anything; it ends every agent's session of the current
  mode (managed: graceful close of each host; terminals: the cutover tool ends each client and its tmux session); it writes the
  new mode last; it bumps each agent's Chat revision. After a switch to Terminals it then starts a terminal for every agent that
  is on and has a selected conversation, resuming that conversation. Conversations carry over in both directions, because both
  modes read the same selected conversation. After a switch to managed, agents are asleep and open at their next input.
- **Refusals** (the route's error codes): `terminal_unavailable` (no working tmux), `codex_agents` (an agent's client is
  Codex), `turns_running` (an agent is in a turn or waits on a question; the owner may confirm with `force` to cut it off),
  `terminal_unclear` (a terminal the cutover tool cannot read), `session_open` (a session did not end), `switch_running`
  (a switch is already in progress). While a switch runs, every opener of either kind refuses with `runtime_switching`.
  A failure half-way keeps the old mode; what was already ended stays ended, and pressing the switch again finishes it.
- **Updates.** An update or an extension install does not start while agent terminals run.
- **Managed is unchanged.** With the setting on managed, or without the file, Chat payloads, prepared agent folders and the
  answers of every existing route are as described in this document, and no tmux process is started.
