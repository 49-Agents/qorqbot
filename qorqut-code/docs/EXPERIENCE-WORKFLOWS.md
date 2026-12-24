# The Learning Applier's two workflows

The Learning Applier (role `learning-applier`, shown as Overseer) finds what goes wrong in how the agents work and
proposes changes to the agentic layer. It does this in two scheduled workflows. The code is in
`qorqut-code/app/qorqut/experience/`; the agent's instructions are the role brief and the skills
`experience-extraction` and `delta-proposals`.

## Flare review (daily, 03:00)

The Learning Applier reviews the open flares and files observations. The Trace (`docs/TRACE.md`) is the ordered record
of what agents saw and did; it is not the Task or Project Timeline. Each flare marks a moment an agent saw a problem,
without saying what happened. The Learning Applier works that out from the tagged items and Trace around the flare.

The run starts with `experience_run_get`; observations already filed by an earlier conversation of the same run are not
filed again. The agent reads every page of `experience_classes_list`, `experience_clusters_list` and `flares_list` with
state `open`. For each flare, `flare_get` gives the tagged items and their events, and the raising agent's events before
the flare. It reads every page and uses `trace_read`, `trace_open`, `trace_search` and `instruction_at` to go further when
needed. It works out what the owner was unhappy about or what went wrong, the actions leading there, the instructions in
force and whether it happened before. Around each flare it looks for four things:

- the owner's complaints and corrections, agent failures, and tools that fail or mislead;
- inconsistent recording: the same kind of information written in different places or ways across clients and projects;
- instructions not followed: `instruction_at` shows what the agent had at the time;
- wasted effort.

`experience_tool_problems` and `experience_tool_patterns` remain optional. `experience_observations_submit` files
observations as before: problems, one per occurrence, never changes. Each carries a class, the Trace event ids that show it,
and an existing or new cluster. The agent closes each flare with `flare_close` and its observation ids; several flares
about one occurrence link to the same observations. A flare that shows no problem about how agents work closes with a
short note and no observations. Flares raised during the run wait for the next run. `experience_run_finish` takes the run
id and a summary of flares closed, observations filed, and flares left open and why.

### Observation classes

Every observation carries a class and the Trace events that show it. A class has a slug (its label in lowercase with
underscores), a label and a definition. Six exist on every installation (the table `experience_classes`, seeded on a new store
and by the upgrade step `observation_classes`):

| Class | Meaning |
| --- | --- |
| `owner_complaint` | The owner's complaint: something went wrong, or the owner gave a rule or a correction. |
| `agent_failure` | An agent did something wrong, or did not do something it should have done. |
| `tool_problem` | A tool failed, misled the agent, or needed a workaround. |
| `inconsistent_recording` | The same kind of information was written in different places or ways across clients, projects or agents, or the same information was stored twice. |
| `instruction_not_followed` | An agent had an instruction, rule or skill that covered the situation and did not follow it. |
| `wasted_effort` | Work that was repeated, thrown away or not needed, or done by hand when it could be avoided. |

The Learning Applier adds a class with `experience_class_add(label, definition)` when none fits (a duplicate slug, or a label
that differs only in case and spacing, is refused) and lists them with counts for all time, 7 and 30 days with
`experience_classes_list`. `experience_observations_submit` requires `class` and at least one event id. Observations filed
before classes existed got the class of their kind where it maps one to one; the rest have none.

`experience_conversations`, the report of the owner's conversations that this workflow used before the Trace, and
`experience_message_get`, which opened one entry of it, are retired: their names stay declared in `composition/catalog.py` so
that a role or saved permission map that still names them is valid, and nothing handles them. `trace_open` opens an event whole.

## Flares

Any agent raises a flare at once when the owner is unhappy, corrects an agent or asks for a change in how agents work,
or when a tool fails or misleads or something else is off. A flare marks the moment for the Learning Applier; it carries
no text, diagnosis or proposal. The agent tags the Signoff, Task or other item the owner reacted to or the problem is
about when there is one, and follows a rule the owner gave from the moment it is said. Work the owner wants done belongs
on a Task; facts about people and companies belong in Context.

| Operation | Arguments and result |
| --- | --- |
| `flare_raise` | Any agent. Optional `items`: 0 to 10 `{kind, id}` entries. Kinds are `signoff`, `task`, `project`, `action`, `table`, `reminder`, `broadcast`, `document`. An unknown id is dropped and named; malformed `items`, an unknown kind or a blank id is refused. Returns `{"flare": FLARE, "dropped": [{"kind", "id", "reason"}], "note": "Flare raised. Nothing else to do: carry on with your work."}`. |
| `flares_list` | Learning Applier, Ordubashy and owner. Optional `state` (`open` default, `closed`, `all`), `agent` (name or id), `cursor`, `limit` (default 50, max 200). Open flares are oldest first; others newest first. Returns `{"flares": [FLARE...], "open_total": n, "next_cursor": c|null}`. |
| `flare_get` | Learning Applier, Ordubashy and owner. Takes `flare_id`, optional `cursor`. The first page returns FLARE, `items` with `kind`, `id`, `title`, `state`, `found` and `events`, `window_start`, the first part of `before` and `next_cursor`. Item events are summary lines, oldest first, capped at the newest 50 per item and 12,000 characters together; oldest lines are dropped first, and `events_truncated: true` marks a cut. Use `trace_open` for bodies. `before` holds the raising agent's events from `window_start` through two minutes after raising; `window_start` is the earlier of one hour before the flare and the earliest item event, at most seven days before it. A cursor page carries only `id`, `before` and `next_cursor`. A message longer than a page is cut as in `trace_read`, with its `trace_open` notice. Every page stays under 30,000 characters. |
| `flare_close` | Learning Applier only. Takes `flare_id`, `observations` (0 to 50 ids) and `note` (text); at least one observation or a nonblank note is required. Refuses a closed flare or an unknown observation id. Records who closed it, when, the running extraction run if any, and the note; links the observations. Returns FLARE. |

FLARE is `{"id", "agent": {"id", "name"}, "conversation_id", "raised_at", "state", "items": [{"kind", "id", "title"}],
"closed_at", "closed_by", "note", "observations": [ids]}`. A missing item's title is null.

`experience_observation_file` is retired and every call is refused with: "Retired: raise a flare with flare_raise instead.
A flare needs no text; tag the Signoff or Task the owner reacted to in items." The "Approve proposed learning" card is
gone; the `retire_checks` runtime pass cancels open cards on the inbox reconcile pass, where `settle_checks` used to run.
Historical rows and rendering stay. The "Filed by agents"
cluster holds older filings and gets nothing new. The handoff carries the owner's rules from older observations filed by the
agent and from observations linked to its flares after the daily review, until an approved proposal names them.

## Review and application (weekly, Sunday 06:00)

The agent reads the clusters and their observations, decides which are ready for a solution, and files agentic layer
delta proposals with `agentic_delta_proposal_submit`. A proposal names the observations and clusters it addresses. The
clusters are a hint: a proposal may take observations from several clusters.

A proposal also names the one target where its change lands, `target_kind` with, for two of the kinds, a `target_name`:

| `target_kind` | Where the change lands | `target_name` |
| --- | --- | --- |
| `core` | Qorqbot itself: the app's code and its built-in agentic layer (shared instructions, built-in roles and briefs, built-in skills, built-in tools: names, descriptions, logic) | left out |
| `plugin` | An agent plugin listed on agent profiles, for example `email-management` or `agent-terminal-control`: its skills, tools or guidance | the plugin's id, from `plugins_list` |
| `extension` | An installed extension, for example `whatsapp`, `telegram`, `google`, `slack`, `treg` or `openrouter`: its tools, skills, code or settings | the extension's id, from `extensions_list` |

A change that touches two places is two proposals. Filing is refused, with a message that says what is allowed, when the
kind is missing, when `core` has a name, when a `plugin` or an `extension` has none, or when the id is not one this
installation has: the plugins are the published plugin packages (an extension's own plugin part counts as the
extension's, not as a plugin), the extensions are the owner's startup selection and every extension folder found at
start. `agentic_delta_proposal_revise` takes the same two fields: giving `target_kind` names the whole target again, giving
only `target_name` changes the name within the kind the proposal has, and giving neither keeps the target. The target
is shown on the first line of the approval request ("Target: plugin · email-management"), in
`agentic_delta_proposals_list` and `agentic_delta_proposal_get` (`target_kind`, `target_name`), and as a small tag in the
Overseer's Delta proposals view. A proposal filed before targets existed has neither field and none is filled in; its
revision has to name one.

Filing a proposal creates its approval request, a Signoff of the Learning Applier with the choices Approve and Reject,
for the owner alone. The proposal's thread is the thread of that Signoff. As in every record's thread, the owner writes
there and Ordubashy answers; the Learning Applier does not write in it and reads what was said through
`agentic_delta_proposal_get` at its next review.

| State | Meaning |
| --- | --- |
| `waiting_for_approval` | Filed; the owner has not chosen. |
| `approved` | The owner chose Approve. |
| `rejected` | The owner chose Reject. |

An answer in words without a choice leaves the proposal waiting and marks it as needing revision
(`needs_revision`). A message in the thread alone does not mark it; the agent reads the thread of every waiting
proposal. `agentic_delta_proposal_revise` changes the proposal and files a new approval request; a request that is
still open is withdrawn. A proposal that is `approved` or `rejected` is final: a new one names it in `replaces_id`.
Nothing is applied on approval.

## Runs

A run is a row of `experience_runs`. `Runs.due` (inbox reconcile pass) queues a run when a scheduled time has passed;
`Runs.step` (native Chat backend pass) starts the oldest waiting run once no run is running and the agent is idle.

- At the daily extraction time, if no flares are open, the slot is recorded as a finished, skipped run and no conversation starts.
  A queued extraction still takes a newer slot while it waits.
- Every run starts in a fresh conversation: the agent's idle conversation is closed and a new one opened whose first
  message names the run.
- One run at a time. A run that comes due while another is running waits until that one is finished.
- A run ends when the agent calls `experience_run_finish`. A run whose conversation ended without it is started once
  more, then given up as `abandoned`. Open flares remain for the next review.
- The first run of a kind is queued only at its scheduled time. Later, a time missed while the service was down is
  caught up.

Starting and watching a run is not specific to the Learning Applier. `Runs.step` hands the queue to the
fresh-conversation driver (`native_chat/fresh_runs.py`, `FreshRuns`), which keeps one start in flight per agent and can
serve several kinds of run for several agents. `experience/runs.py` shows it the `experience_runs` table through
`ExperienceSource`, a `RunSource`; the role, the two kinds, the schedule, the windows and the kickoff text stay in
`runs.py`. The driver's rules for an agent with runs of several sources are written at the top of `fresh_runs.py`.

Settings (environment of the service):

| Variable | Default | Meaning |
| --- | --- | --- |
| `QORQUT_EXPERIENCE_EXTRACTION_AT` | `0 3 * * *` | Five-field cron expression, or `off`. |
| `QORQUT_EXPERIENCE_REVIEW_AT` | `0 6 * * 0` | Five-field cron expression, or `off`. |
| `QORQUT_EXPERIENCE_TIMEZONE` | not set | The zone the two times are in (IANA name). |
| `QORQUT_SHOW_THINKING_SUMMARIES` | `true` | `true` or `false`. Whether a managed Claude Code session is started with `--thinking-display summarized`, so the API returns a summary of each thinking block and the session file holds its text (the Trace's `thinking` events carry it). Off, the client is started without the argument. A change takes effect when an agent's session next starts; any other value stops the service at start. |

The times are in the owner's time zone (`runs.zone_name`). It is the first of these that names a real zone:
`QORQUT_EXPERIENCE_TIMEZONE`, the owner's timezone setting, the installation's `QORQUT_TIMEZONE`, the zone of the computer the service runs on (`TZ`,
then what the system says), and UTC when none does. The Runs tab shows the zone in use.

`experience_run_request` queues a run now, outside the schedule (owner, Ordubashy or the Learning Applier).

## Who can call what

The host policy (`composition/policy.py`, `_experience`) gives `flare_raise` to every agent. `flares_list` and
`flare_get` are available to the Learning Applier and Ordubashy, and the owner through the dashboard; `flare_close` is
for the Learning Applier alone. The other run tools are for the Learning Applier, and reads (`experience_run_get`,
`experience_run_request`, `experience_clusters_list`, `experience_cluster_get`, `agentic_delta_proposals_list`,
`agentic_delta_proposal_get`) are for the Learning Applier and Ordubashy. The Overseer's Changes view has Flares, Delta
proposals, Observations and Runs. A proposal's page shows its approval request and thread in place.

## Tables

`experience_runs`, `experience_clusters`, `experience_observations`, `agentic_delta_proposals`,
`agentic_delta_proposal_links` (`experience/schema.py`; added to an existing store by `migration/experience.py`).
`flares` records the agent, conversation, time, state, closure, run and note; `flare_items` holds tagged item kinds and ids;
`flare_observations` links flares to observations. The `flares` upgrade step adds these tables. The owner's
check of a rule (`owner_check`, `check_signoff_id`, `checked_at` on `experience_observations`) is added to an existing
store by the `rule_checks` step of the ordered upgrade (`migration/upgrade.py`, `migration/rule_checks.py`). The target of
a delta proposal (`target_kind`, `target_name` on `agentic_delta_proposals`) is added by the `delta_proposal_targets` step
(`migration/delta_proposal_targets.py`): two nullable columns added with `ALTER TABLE`, which leaves every stored row as it
was. Reverting drops them and refuses while any proposal has a target unless told to discard them. A build with this
step refuses a store that has not taken it, so `python -m qorqut.migration.upgrade apply` runs before the build starts.
