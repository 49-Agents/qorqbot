> **v1.2 reader note:** this file retains earlier bootstrap integration evidence. Current installation paths and lifecycle come from [the operating guide](../../../docs/v1.2/OPERATING_GUIDE.md); current inbox delivery from [Inbox](../../../docs/AGENT-INBOX.md). Old acceptance/version statements are not new rollout requirements.

# Profile And Bootstrap Integration

The backend constructs one AgentConfigResolver(database, projects_root,
registry, plugin_handlers={"email-management": validate_email_package}). Each
trusted plugin handler has signature
validate(package: ArtifactPackage) -> None and is registered by the domain
adapter, never imported from an authored manifest. Missing handlers make a
granted profile unready. The operation descriptor's plugin_aliases map is the
only alias grant authority. Config discovery uses registry.required_plugin_for
and invocation enforces the same lookup before canonicalization; requests_create
keeps its generic canonical permission. Domain payload grants are also checked.

AgentOperations(resolver).register(registry, application) installs profile and
catalog reads plus agents_create/update/deactivate, permissions_set, and
plugins_enable/disable. CatalogOperations(catalog, sources=...) installs
roles_publish/plugins_publish. Source registrations are trusted service paths
mapped by source ID to (kind, repository_root, manifest_relative_path).

The application policy uses the same resolve_operation_policy helper as config
provenance. Its context refresh calls resolver.refresh_invocation_context(ctx,
uow), which reads the existing transaction. Full resolve_agent_config runs at
the authenticated request boundary and rejects invalid mandatory configuration.
For a worker or policy callback, resolver.profile(principal,
connection=uow.connection) returns (AgentProfile, indexed_row), and
resolver.packages_for_profile(profile, connection=uow.connection) validates
the pinned artifacts and trusted plugin bindings without context composition.

Both operation registrars install their custom target resolvers. The shared
FileApplier resolver dispatches artifact_files to CatalogOperations.
resolve_file_target and agent_bootstrap_files to AgentOperations.
resolve_file_target; other registered document resources go to their document
adapter. Every profile principal, credential revocation, initial
plan, and artifact file effect is represented in the frozen ChangeSet.
AgentOperations.validate_targets verifies the exact authored source bytes and
artifact integrity again on approval/application. Preparation never replaces
that application validation.

## Owner HTTP

POST /api/project/{slug}/agents/{agent_id}/permissions invokes permissions_set with
arguments {agent_id, overrides} and InvocationOptions(expected_revision,
idempotency_key). The override map replaces the old map; omitted keys inherit.
Success data is {agent_id, profile_revision, overrides, effective_config_id}.

Retired migration records need no invented role. A row with status retired may
hold sanitized archival profile_json. Default agents_list excludes it;
agents_get and agents_list(include_inactive=true) return the separate
{agent_id, name, display_name, status: "retired", profile_revision,
archival_record: true} DTO. It has no active role or plugin fields. Effective
config, permission inspection, and mutation reject it as inactive_agent.

The effective DTO contains explicit role, scope, plugins, tool_policy.overrides,
profile_revision, effective_config_id, configuration_revision,
context_refresh_required, mandatory_context, skills, tools, preparation, and
delivery. Tool rows use canonical_operation, exposed_aliases,
input_schema_version, plugin_requirement, effective_mode, supports_signoff,
source, available, and optional denial_reason. MCP discovery uses the same
current available rows and filtered aliases. Each call still passes through
the application's current authorization and domain grant checks.

## Local Preparation

The dashboard's existing preparation boundary delegates to
qorqut.bootstrap.preparation.prepare_agent(resolver, authenticated_agent_principal,
endpoint=shared_service_url, versions={"claude-code": observed_claude_version, "codex": observed_codex_version},
interpreter=installed_python). This trusted backend function prepares an already
approved profile; it is not an agent mutation endpoint. The temporary existing
server --prepare-agent compatibility entry delegates identically after resolving
the registered project and agent UUIDs. Do not infer role from a directory.
Prepared folders must be inside the registered projects root.

An initial legacy projection requires migrate_legacy=True only as part of a
reviewed migration. Normal preparation repairs known managed projections and
removes revoked generated skills; unknown Qorqut skill subtrees are errors.
No preparation code touches personal CLI configuration, starts a model session, or starts an MCP process. Credentials are opaque token_urlsafe(48) values;
the database stores their unprefixed SHA-256 token_hash and credential ID.
The local credential is mode 0600 and never appears in public configuration.

Both CLI projections use the same registration and scoped credential through the local MCP bridge. Claude
loads `.claude/skills`; Codex loads `.agents/skills`. Both trees are generated
from the same pinned bytes, never independently authored. The same writer removes
revoked skills from both trees. Codex configuration uses the TOML serializer;
hooks live in `.codex/hooks.json`. An existing unmanaged Codex file requires
explicit migration before preparation overwrites it.

### The start file

`AGENTS.md` is the one start file of both clients. Preparation writes it, from the
configuration and the skill files it is about to write, so the text is on disk
before a client opens. It holds, in this order: the workspace text (identity,
orientation, delegation, the software boundary, extension orientations, connection
guidance, code roots); the managed rules; the startup context (the inbox session
note, the mandatory context's own sections and a fixed pointer line for the live
briefing); the always-loaded skills, for
the configured Ordubashy only; the skill discovery section; and, last, the work
loop (`agents/role_workflow.py`, one text for every agent, in AGENTS.md only). The
first-conversation line and the get-set-up skill are not in it: the start hook
delivers them while the owner is new. `CLAUDE.md` is its own opening paragraph, the
inbox guidance and the line `@AGENTS.md`, which Claude Code expands. Where a
client's command is meant, the text names both clients' commands.

The managed runtime prepares an agent just before it starts the client, for a new
conversation and for a resume, and the Terminals mode prepares when it opens the
terminal, so the file is as current as that preparation. The live briefing is not in
the file: a fixed pointer line, the managed runtime-instructions message
`startup-briefing-pointer`, says the briefing arrives in the opening message when a
new conversation is opened by Qorqut and with its wake notice when the work state
changed or the last briefing is unknown. An owner Chat message opens the session
as itself and carries no briefing.
Otherwise it is read with
`agent_context_get` (inventory=true) and `agents_activity_list`. A change to the rules, the context or
the skills while a conversation runs is not delivered to it; it reaches the next
conversation through the next preparation. Preparation also removes
`.qorqut/startup-instructions.md`, `.qorqut/startup-context.md` and
`.qorqut/startup-skills.md`, where earlier versions kept this text; nothing reads or
writes them now. AGENTS.md counts as a file of both clients when preparation checks
for drift.

Preparing the same agent again with nothing changed but live state writes a
byte-identical AGENTS.md. Claude Code re-sends a changed AGENTS.md in full after each
idle close (15 minutes) and resume, so a file that changes without need costs its
whole length again on every resume. The guard test
`tests/test_agents_md_stability.py` fails when AGENTS.md changes between two
preparations with only live state changed.

Codex reads at most `project_doc_max_bytes` of the file. The managed launcher
passes 1,048,576 (`managed_runtime/clients.py`), and preparation refuses, with a
plain error, to write an AGENTS.md longer than that. A Codex the owner starts by
hand in an agent's terminal gets no such argument and reads Codex's own default
limit.

An ecosystem Ordubashy profile whose adopted, role-owned skills include
`qorqut-role-operations-delegation` receives a Codex `[agents]` block with
Luna/low defaults and a three-helper limit. These defaults apply only when the
owner explicitly requests a native Codex subagent. Ordinary delegation uses the
permanent global team; durable delegated assignments require explicit selection.
If dispatch is unavailable, Ordubashy first tries another suitable worker or
repairs the obstacle, then may perform authorized work directly when useful.
The parent yields for completion/blocker inbox delivery rather
than repeatedly polling status. The role skill selects medium worker effort for
source comparison. Existing Ordubashy pins
without that exact role skill, plugin lookalikes and every other role retain the
prior configuration. Native children inherit the parent's scoped MCP and current
approval/sandbox settings; they are bounded helpers, not registered agents, and
must not bootstrap, own an inbox watcher or consume events.
Publish the companion role, adopt its immutable pin, reprepare the intended
workspace and refresh the session before relying on these settings.

Durable work is a separate gate: only the 1.34.0+ ecosystem Ordubashy artifact,
the role-owned delegation skill and explicit `manage_delegated_assignments`
profile capability enable it. The parent keeps the Ordubashy role default
(`gpt-6-luna`, high); the Luna/low native-child defaults are unchanged. The six durable
operation policies do not grant that capability. Core migrations 078–083 and
the restricted binding/application checks are present; action receipts retain
the trusted binding and approved plan revision, assignment-linked messages
retain worker attribution, and migration 081 provides exact linked-event
claims and outcome-plus-ack settlement. A local supervisor is attached only to
the prepared parent Codex watcher and launches a separate `exec`/`resume` child
only on Codex CLI 0.155.x. It uses a separate private state directory and
generation-bound credential, ignores user/project config, disables Apps,
plugins, shell, browser, code mode, web search and native subagents, and exposes
only the required Qorqut MCP server. The parent remains the sole inbox
consumer; ambiguous/unlinked events remain visible to it. Waiting work releases
worker capacity and can be woken by an exact linked event or persisted due
time. Migration 083 keeps failed-execution retries separate from claim counts,
so normal wait/resume continuations do not spend the bounded retry budget. A
parent session replacement fences a live child and queues it for
checkpoint-based recovery by the next trusted watcher; this is not a standalone
daemon when no parent watcher is alive. Unsupported CLI versions and
unprepared registrations remain queued with a visible reason. The source
implementation has not been activated or live-trialed; do not treat it as
rollout approval. Limits and recovery boundaries are in
`../../docs/ORDUBASHY-DURABLE-DELEGATION.md`.

The shared service issues no provider credentials: GitHub and Git are the upstream
clients, authenticated the ordinary way inside the agent's shell tools.
Readiness is reported per CLI. Missing or drifting files in an unused CLI do not
block the other. The old `prepare_claude_agent` entry remains a compatibility
wrapper. The profile's existing `runtime` field is descriptive, not a lock on
which CLI can use its identity; opening either does not mutate the profile.

Minimum contracts are Claude Code 2.1.263 and Codex CLI 0.170.0 (both come from `agent_cli_install.MINIMUM_VERSIONS`). These checks do
not establish login or host sandbox compatibility. Prepared Codex uses a
restricted permission profile; legacy personal `sandbox_mode` settings override
such profiles and must be reconciled by the owner. Do not disable the sandbox.

Qorqbot never edits the CLIs' own trust files (`~/.claude.json`, `~/.codex/config.toml`) and asks the owner for no
folder consent in managed mode: an agent runs headless as a managed session, so no trust prompt can appear. In Terminals mode the folder-trust consent in Settings applies. The Claude host passes the
prepared launch settings with `--settings`; the Codex driver asks `hooks/list` for the current hash of each prepared hook
and trusts exactly those hashes for that session through launch options.

Claude account connectors (Gmail, Calendar, Drive and others) belong to the
owner's Claude account. Qorqbot does not list or set them up; when an agent
has one, `qorqut/connector_gate.py` blocks its calls that change something
until the owner approves them. Every agent runs Claude in bypass mode with
the prepared settings file. Agents browse with Qorqbot's own browser
control (`browser_turn`, docs/BROWSER-CONTROL.md), not with local connectors.

Codex reviews the exact hook definition, including its command. Embedding an
archive release's Python path in that command invalidated trust whenever agents
were prepared against a new release. MCP could remain connected while bootstrap,
activity observations and the inbox watcher were all skipped. A prepared file or
an MCP connection alone is therefore not evidence of automatic inbox delivery.

Prepared Codex hooks now call `/bin/sh <workspace>/.qorqut/codex-hook` with one
fixed mode (`bootstrap`, `lifecycle`, or `activity`). This protected, hash-checked
projection dispatches only those fixed helpers through the selected installed
Python. Repreparation updates the interpreter inside the helper without changing
hook definitions. Credentials and authority still come from the same registration
and service. This does not grant or bypass native hook trust; changes to the hook
definition itself still require review.

Migration: deploy core, reprepare affected agents, then review the new hooks once
with Codex's `/hooks`. Existing sessions that never bootstrapped must be resumed
or started after that review so native bootstrap can claim their own consumer
UUID. Do not fake startup, copy a different consumer UUID, acknowledge pending
messages, or inject a prompt to conceal missing delivery. Verify a current-session
bootstrap receipt, activity registration and the `native_session_owners` row naming
this exact session, binding and generation; old lock files do not establish an owner. Preserve
the old conversation until recovery has been verified.

Project creation is the Global `project_create` operation (the configured Ordubashy is its only caller), not a bootstrap
step: it registers the project and makes the `projects/<slug>` folder with empty `code` and `work` folders. It
creates and prepares no agent, document, Task, routine or external registration; the global agents reach a
new project at once with no profile write. There is no
seed CLI or template scaffold. Existing preparation preserves current pins and authored content.

register_context_sources registers authored metadata_json.bootstrap_key values:
foundation, ecosystem-agent, ecosystem in namespace global; product, icp, brand,
positioning in the project UUID namespace. Global paths are relative
to the operations root and sit under files/instructions/ (operations/context-graph is
reserved for the published Context graph; Global context/ documents are a separate authored tree); project paths are relative to the
registered project folder. Core
pillars require one structurally parsed Agent Brief section. Existing folders
and external file changes require explicit migration/reconciliation.

## Authenticated Hook HTTP

POST /api/agent/bootstrap takes {registration_id, session_id, event,
last_effective_config_id?, runtime?}. Runtime defaults to `claude-code`; `codex`
selects only its projection checks and hook adapter. Authenticate the bearer first, then call
resolver.bootstrap(principal, **arguments). Allowed events are startup, resume,
clear, compact, fork, prompt. Return the canonical status/data envelope. The
response includes ready, effective_config_id, refresh_required, reload_skills,
preparation, the full mandatory_context and a fresh work_briefing when required.
The hook delivers none of that text: it uses mandatory_context for the hash of its
receipt, and the mandatory context's own text reaches the client through AGENTS.md
(see the start file). The briefing is not in AGENTS.md: a conversation that continues
earlier work receives it in the compaction opening
([Compaction](../../../docs/COMPACTION.md)); any other conversation reads it with
its tools, as the file's pointer line says.
Preparation retries temporary connection/gateway failures, maintenance and storage
contention on a 30-second cadence within a 180-second window, with each request
limited to 15 seconds and the remaining budget. Identity and payload remain the
same. Permission, registration and configuration failures are not retried. Only
successful normal context delivery clears an existing preparation blocker.
Generated Claude and Codex bootstrap hooks allow 240 seconds for preparation and
post-delivery bookkeeping. Existing agent folders must be prepared with the new
integration during an explicitly approved rollout; source deployment alone does
not update their hook commands or timeouts. Other operations are not replayed.
The briefing uses existing authorized domain reads, never model calls or a new
store. agent_config_get also returns it for explicit refresh. Work changes do not
alter effective_config_id or force preparation. An unchanged prompt
does not reconstruct or return the bundle; cache invalidation includes mandatory
source revisions and external file stat changes followed by hash verification.

Bootstrap repairs two kinds of service-generated drift under the preparation lock.
When a core or package change alters only the instructions of already selected
skills, it rewrites those managed skill files for both CLIs if every one still
matches its recorded hash; role/plugin pins, credential, settings and sessions
are unchanged. Claude tool permissions are refreshed the same way. A changed
skill set, edited file, pin change or credential problem still returns
`reprepare_required` for an operator.

After successful, inbox-enabled bootstrap, the HTTP boundary calls the shared
inbox service with the authenticated principal and registration. A previously
unseen UUID on `startup`, `clear` or `fork` atomically reserves that agent's
inbox and returns `inbox_consumer_id` (the native session UUID) to both CLIs.
The existing `session_registrations.metadata_json.inbox_startup_claim` records
the one-time claim. No new table, endpoint, role permission or client launcher
is introduced. Reservation does not report a successful watcher heartbeat;
the matching watcher must check before inbox reads/acknowledgements.

Repeated startup is idempotent. Resume, compaction and prompts do not take over.
A session whose hooks never delivered but left a local preparation failure sends
its first later hook as `startup`, so a blocked or offline startup still claims.
Once replaced, a session receives `inbox_session_superseded` on bootstrap,
polling, reads and acknowledgements, even after release/expiry of the newer
lease. The shared watcher exits on that response, and its old release cannot
affect the newer owner. Pre-upgrade sessions keep legacy consumer behavior until
the first fresh managed startup for that agent. Claims do not inspect, change or
acknowledge pending events or subscriptions. Keep the session claim records and
current watcher row when maintaining operational history: they prevent replay.

POST /api/agent/bootstrap/receipt takes {registration_id, session_id,
effective_config_id, bundle_hash, event, emitted_at}. Authenticate and call
resolver.record_delivery. This records bytes emitted by the hook, never proof
that a model consumed or obeyed them. bundle_hash validates mandatory configuration. A start's receipt names the
configuration the hook was answered with. A prompt that finds a changed
configuration, or recovers a missed start, delivers no rules, context or skills,
and its receipt records the session at the current configuration so that the
following prompts are cheap again. It grants
no authority and never acknowledges context reviews. Requests must reject unknown/actor/cwd
fields and bind each registration to the authenticated principal.

On both CLIs an owner prompt receives the managed response-style reminder even
when the configuration is unchanged. For Ordubashy, identified system inputs
(including role activation, inbox notices and compaction handoffs) skip the
intake, context-lookup and style reminders. Older clients that omit the prompt
keep the reminders. A prompt whose configuration is unchanged does not create a
configuration delivery receipt. Explicit
owner preferences and requests for detail override the brevity default.

SessionStart emits only what exists for this session and cannot be in a file written
before it: the first-conversation line and the get-set-up skill while the owner is
new, the inbox binding's outcome (`Inbox notices are paused: <reason>.` when the
binding failed), the `SESSION ID` line, the **Environment and credentials (names
only)** section, and the start texts of the agent's extensions (what does not fit the
hook's room goes to `.qorqut/extension-notes-start.md`). On Claude Code it also
carries `reloadSkills`. It carries no rules, context, always-loaded skills or
discovery section; those are in AGENTS.md. A failure or a pending
refresh emits a visible notice (and says the instructions already in the
conversation stay in force); a recovered start adds the recovery sentence. Neither
hook installs a second skills hook. The AGENTS.md budget
is the Codex limit above; the always-loaded skills keep their 120,000-character
budget. The hook's output on Claude Code has to stay under 9,500 characters
(`CLAUDE_HOOK_LIMIT`); nothing is written to a file when it does not, so the
get-set-up skill (about 3,000 characters) and the environment section (at most
2,400) are what it has to fit. Ordubashy opens the Qorqbot guide, project tables and email management
skills when the work calls for them.
Every agent's AGENTS.md also carries the skill discovery section
(`render_discovery`, after the always-loaded skills): one line for each
skill installed in the agent's `.claude/skills` or `.agents/skills` that this start
does not load in full, saying "<kind of work>: read <skill>". The managed skills
come first, from the files preparation is writing; then any other skill folder
already in either directory whose SKILL.md reads and has a front matter, each once. The wording is the
same for both clients: its header says to read a skill with the Skill tool in Claude
Code or by opening `.agents/skills/<name>/SKILL.md` in Codex. For the configured
Ordubashy, the always-loaded skills (and the get-set-up
skill while the line is set when the file is written, because the hook loads it then) are left out. The work phrase names the kind of work the skill is for. It is the `read_for`
value in the skill's front matter, so a skill from an add-on brings its own; a
skill without one gets a line built from its description.
On Claude Code the skill-read gate enforces the section (`activity_hook.py
--skill-gate`, a `PreToolUse` hook for `mcp__qorqut__.*` and a `PostToolUse` hook
for `Skill`). A Qorqut tool named in backticks in a listed skill's `read_for`
(`name_*` is a prefix) is refused, naming the skill, until that skill is read with
the Skill tool in this conversation (a per-session record under
`.qorqut/skill-reads/`). An `operations_batch` call is checked by the calls
inside it. The gate reads the installed skill folders at each call
through the prepared `.qorqut/agentic-instructions.py`, so a skill refresh at
bootstrap is seen at once. At most three refusal rounds per skill and
conversation (refusals within 10 seconds of a round's first are that round), then
the calls go through and the record says so. Any fault lets the call continue.
UserPromptSubmit blocks when unready and never delivers rules, context or skills,
whether the configuration changed, a refresh was required or a missed start is
being recovered. It carries the first-conversation line (without the skill) while the owner is new, the
reminders, Ordubashy's operational-intake reminder on every owner prompt, the
`owner_message` texts of extensions, and, for a managed replacement conversation,
the compaction opening's gate (the opening is admitted with no text added). Cached prompts can additionally emit a
short uppercase inbox recovery reminder when `inbox_watcher_check_needed` is
true. This advisory bootstrap field checks agent-level heartbeat freshness
(five minutes plus one minute of grace) and lease expiry; it is not proof of
current-session watcher ownership. No extra receipt, inbox acknowledgement,
process launch or tool gate is produced by that reminder.

For Dev only (the server-supplied `review.role_id`), every hook observes a
private per-registration/session receipt `.qorqut/delivery/<sha256>.review.json`
before the cached return: counts, bounded native Codex turn IDs (kept across a
review reset), the acknowledged `work_reviewed_at` and a due flag, never prompt
text. Lifecycle events, server-verified inbox notices and this registration's
checkpoint continuation never count. The fourth unreviewed owner message adds a
quiet review reminder on cached and full bootstraps; a full bootstrap reserves its
room ahead of optional memory and environment text. A receipt failure never blocks
the owner; it is reported as `bootstrap`/`review` (call site `bootstrap.review`).
The helpers read only the fixed generated
registration/credential and their own receipt files. With explicit service-level
transcript capture enabled, successful hooks also copy only the supplied,
matching CLI session into the registered agent's folder. Capture defaults to on
and can be explicitly disabled by the service owner during preparation.
Stop/SessionEnd use the same bounded copy adapter. DeepSeek reads only these
project-local copies. See `../service/README.md` for scope and failure behavior.
Service revocation remains authoritative on the next call regardless of old
prompt text. Setting-layer and personal/managed-source presence are explicitly
not_inspected. Compatibility tests pin Claude 2.1.263's generated contract;
live conversational acceptance remains an owner-run rollout check.

The native hook composer supports Claude and Codex. Inbox delivery is backend-owned; neither adapter starts Monitor or an inbox watcher. The exact native binding, current process evidence, durable input arbiter and raw transcript capture are described in [Native Chat](../../../docs/v1.2/NATIVE_CHAT_CHECKPOINT.md) and [Inbox](../../../docs/AGENT-INBOX.md). The backend delivers through the agent's managed session; it is not an agent-managed polling loop. Only explicit inbox tool calls acknowledge events.

Activity observations and checkpoint credentials always use the exact registered
workspace. Claude may continue after its cwd changes only when that registration's
protected session observation proves the same agent, registration, session,
runtime and live native owner/process start, with matching boot and PID namespace
and no offline prior state. This preserves activity and Stop checkpoints; cwd does
not grant project authority. Codex keeps its registered-workspace cwd check.
Generated hooks adopt source changes through trusted preparation; source edits alone
do not update an existing agent folder or recover an already stale watcher/session.

Generated agent-local Codex configuration explicitly sets
`shell_environment_policy.inherit = "all"` and `ignore_default_excludes = true`
so shell tools retain the environment the session (or terminal) was started with, including
credentials. No values are copied into generated files. Explicit user/managed
filters are not cleared. This changes neither filesystem nor MCP authorization.
The service's environment must already contain a variable for Codex to inherit it;
an open session keeps the environment it started with, so a Global Settings change
reaches an agent at its next session start.

## Work loop

The work loop is the last section of AGENTS.md (`# Work loop`), written once at
preparation for every agent; no skill and no command carries it, and no session is
sent a first message of Qorqbot's own to start it. It establishes the task/inbox
work loop from the start of every conversation and across resume/compaction,
preserving explicit pauses and current approval requirements. An agent prepared by
an earlier version has the `role` skill folders it was given removed at its next
preparation. See [Work loop](../../../docs/ROLE-WORKFLOW.md) for operational limits and
owner-run acceptance.

### Temporary storage contention

The shared Claude/Codex composer retries explicit `busy` bootstrap errors up to
three times with the same registration, session, lifecycle and configuration
payload (250ms and 750ms delays; bootstrap requests capped at 15 seconds).
Other errors are not automatically retried. Failed preparation remains blocking.

A private, session-local `.qorqut/preparation-recovery/` marker tells an existing
inbox watcher to suppress ordinary reminders while preparation is blocked. The
watcher keeps its normal lease checks and probes bootstrap every five minutes.
It announces the pause once and readiness once per failed hook attempt. A probe
never delivers configuration or clears the block: only successful hook delivery
clears the marker and explicitly tells the agent that preparation recovered.
These advisory files do not change service authority, acknowledge inbox events,
or start an agent. Normal reminders resume after successful preparation.

### Environment and credentials section

Full lifecycle/refresh bootstrap responses include a separate `environment`
metadata object. It uses the agent's policy-checked `environment_list` scope.
Every agent is global, so the bootstrap lists Global bindings; `environment_list`
in a selected project adds that project's bindings, which override Global ones.
Explicit tool denials are respected. No secret values are returned.

The shared Claude/Codex hook renders **Environment and credentials (names only)**,
with Settings names, origin and configured/empty state separately from inherited
startup-process variable names. Settings presence is not proof of injection into
an execution tool, nor credential validity or authority to act. Agents should
check presence in the actual tool process before claiming access is unavailable.
The inventory is bounded to 30 Settings entries and 2,400 characters; pagination
is available through `environment_list`. Space-limited bootstraps use a short
lookup reminder, or omit it if even that would exceed the context budget.
Only a start (SessionStart) carries the inventory. It stays in the hook, because the
startup-process variable names exist only in the hook's own process; this change
does not inject credentials into processes or restart sessions.

### Operator-selected Codex bypass

Trusted host preparation accepts `codex_permission_mode="bypass"` on
`prepare_agent`. Select it only with the owner's explicit instruction for that
agent. It generates `default_permissions = ":danger-full-access"` and
`approval_policy = "never"`, with no scoped filesystem profile or deny overlay.
This grants the model host filesystem access; Qorqut MCP authorization and
project Signoffs still apply. Claude settings and other agents are unchanged.

The selection is saved in the machine registration's projection metadata and
preserved on subsequent preparation. Pass `codex_permission_mode="scoped"`
to revoke it. Every agent is global (ecosystem scope), so new agents default to bypass;
scoped access is an explicit selection. Explicit saved selections survive re-preparation. Both modes use
`approval_policy = "never"`; configured MCP servers use
`default_tools_approval_mode = "approve"`. Scoped filesystem denies remain in
force: out-of-scope requests fail instead of prompting. Qorqut server-side
permissions and Signoffs remain unchanged. This is a trusted
preparation option, not an agent-callable permission change. Do not edit generated
config files or their recorded hashes: normal bootstrap integrity checks remain
active. Existing Codex conversations must reload/select Full Access after the
operator prepares them; preparation does not start a model turn or restart a
session. In bypass mode Codex should not need to persist per-tool approval choices.

### No-prompt defaults for both runtimes

All prepared Codex MCP servers explicitly approve tool calls. The service still
checks each call's grants, scope and Signoffs. Scoped agents never prompt for a
sandbox escape; an action outside their grants fails.

Claude local settings select `dontAsk` with explicit allow rules for Qorqut MCP,
role-declared MCP connections, reads, web tools, and writes to existing allowed
paths. Every agent is global (ecosystem scope), so its settings also allow host
tools and carry no generated filesystem deny rules. The trusted launch file
`.qorqut/claude-launch-settings.json` selects `bypassPermissions`; the local settings keep
`dontAsk`. Claude ignores bypass when set only in project settings, so the managed host starts
Claude with it explicitly (`--settings <workspace>/.qorqut/claude-launch-settings.json`) and answers
every permission request itself, allowing when the launch settings say bypass and denying otherwise;
no permission request reaches the owner (questions an agent asks on purpose still do). Only Qorqbot's
own downloaded copy runs, named by its stable `tools/<provider>-current/` path
(`qorqut/agent_cli_launch.py`), and it is started so that it never updates itself:
`DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1` for Claude Code and
`-c check_for_update_on_startup=false` for Codex. The owner's own CLI is never touched.

Claude Code's own memory (the notes it keeps for itself under its configuration folder) is off in
everything Qorqbot starts: the launch file carries `"autoMemoryEnabled": false`, and managed sessions,
worker runs and Context filing runs are started with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`. Both act on
that one launch and change nothing in the owner's own Claude Code settings, so Claude Code used
outside Qorqbot on the same computer keeps its memory. Codex's own memory is off the same way: every
managed session is started with `-c features.memories=false`, and worker runs and Context filing runs
disable the feature in their own launch. What an agent has to keep is filed in Qorqbot's records
instead (Task, Context, or the Learning Applier's queue).

On a download installation set up from this version on, both clients also keep their folder inside
the installation (`instance/home/claude` as `CLAUDE_CONFIG_DIR`, `instance/home/codex` as
`CODEX_HOME`; `tools/distribution/native_launch.py`, `client_homes`). Qorqbot then has its own
sign-in for each client, and the instructions, skills, commands, hooks, MCP servers and settings the
owner keeps for their own use of the client do not reach an agent. An installation set up earlier
keeps the owner's folders.

Already-open Claude sessions keep their launch settings until the session is
closed and opened again; preparing files never sends model input or kills a
session. Personal/managed ask rules, interaction tools, and platform-enforced
restrictions are not silently rewritten. The no-prompt policy addresses tool
permission dialogs, not questions about missing project information.

## Codex model defaults

Prepared workspaces start on owner-chosen role defaults (`ROLE_MODEL_DEFAULTS` in
`codex_config.py`), for the supported global roles in ecosystem scope only:
Ordubashy `gpt-6-luna` with high reasoning; Learning Applier `gpt-6-astra` with
low reasoning; workers start on Ordubashy's persisted model and effort. Any other
role or scope gets no model default. No Fast/service-tier override is added.
These are project startup defaults, not launcher arguments or model
restrictions: an owner can select another client, model and effort per agent in
Settings (applied at the agent's next session start), and a resumed conversation
keeps its own selection. Codex may still
warn that saving a user-wide default is shadowed by the project default; that is
different from changing the current conversation.

Preparation updates generated configuration, not running session choices. Open
sessions started with an explicit model keep that selection. Deployment and
agent preparation are required to activate this source change. Roles, task
workers' explicit assignment choices and personal `~/.codex/config.toml` are not
changed. The conversation-preservation check
here covers Qorqut's owner-facing managed Codex session.

The opt-in loopback-only contract `QORQUT_TEST_CODEX_MODEL_DEFAULTS=1` exercises
the installed CLI with synthetic responses and no production credentials: default
Luna request, explicit Astra/high choice, then a resumed conversation without
a forced model flag.


## MCP reconnection across releases

The generated `qorqut` server uses a protected `.qorqut/mcp-bridge` stdio
launcher for both Claude and Codex. Its process belongs to the CLI, so a dashboard
restart does not close the local pipe. The bridge forwards JSON Streamable HTTP
to only the registered service's `/mcp`, reads scoped credentials per request,
and never prints credentials or provider exception details.

On the next request after a service restart, an expired MCP session is replaced
immediately. Temporary outages retry with 0.25, 0.5, 1, 2, then 5 second backoff
within a 60-second request budget, including discovery and execution. Individual
HTTP requests allow at most 60 seconds, capped by the remaining budget. Recovery
initializes and acknowledges the new remote session, refreshes
the tool inventory and notifies the CLI that tools changed. Startup/tool timeouts
allow 240 seconds; Claude's startup setting is local to the prepared agent folder.
Exhausting the budget returns an error but keeps the bridge alive and repairs its
connection in the background. Background discovery gets 60 seconds per attempt.
A background repair cannot complete a request that already returned an error.
It does not restart the session, the terminal or the model.

Discovery and known read-only calls may be replayed. A call rejected for an
expired session, or one that failed before connecting, can be sent after recovery.
A write whose response was lost is never automatically repeated: the agent gets
an unknown-outcome error and must reconcile or use the exact original idempotency
key. Authentication, preparation and configuration failures stop immediately.
The bridge does not clear a bootstrap blocker, fabricate context delivery or
bypass current tool permissions. Bootstrap still uses the normal hooks.

This bridge targets Qorqut's existing JSON HTTP endpoint, not arbitrary streaming
MCP servers. Other configured MCP servers keep their connections. Existing bridge
processes retain imported code: selecting a new persistent helper artifact affects
new bridge starts, not an already-open pipe. A supported native MCP reconnect can
start the new helper without restarting the conversation; do not claim rollout
from a configuration rewrite, helper selection or backend deployment alone.
An old direct-HTTP configuration needs explicit preparation/adoption first. Once
the corrected bridge is running, routine service releases need no manual
reconnect. No live preparation is performed by source development or these tests.

Focused checks: `tests/test_mcp_reconnect.py` (including a real stdio subprocess
and loopback HTTP session replacement), `tests/test_preparation_busy_recovery.py`,
and the selected preparation/projection cases in `test_dual_cli.py` and
`test_agent_configuration.py`.
