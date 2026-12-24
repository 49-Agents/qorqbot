# The Learning Applier's two workflows

The Learning Applier (role `learning-applier`, shown as Overseer) finds what goes wrong in how the agents work and
proposes changes to the agentic layer. It does this in two scheduled workflows. The code is in
`qorqut-code/app/qorqut/experience/`; the agent's instructions are the role brief and the skills
`experience-extraction` and `delta-proposals`.

## Experience extraction (daily, 03:00)

The agent reads the Trace of every agent over the run's period and files observations. The Trace (`docs/TRACE.md`) is the one
ordered record of what every agent saw and did; it is not the Task or Project Timeline. The period is the run's `period` from
`experience_run_get`.

In every agent's trace it looks for four things:

- the owner's complaints and corrections, agent failures, and tools that fail or mislead;
- inconsistent recording: the same kind of information written in different places or ways across clients and projects;
- instructions not followed: `instruction_at` shows what the agent had at the time;
- wasted effort.

| Tool | What it returns |
| --- | --- |
| `trace_overview` | Events per agent, hour and kind, failed tool calls per tool and error code, restarts, the busiest hours. Read first. |
| `trace_read` | One page of the period in time order. The owner's and the agents' messages in full, everything else as a line with an event id; `expand` names the kinds whose bodies are included. Paged with `next_cursor`. |
| `trace_open` | One event with its whole body, paged when large. |
| `trace_search` | Events that match a text, newest first, with an excerpt and the event id. |
| `instruction_at` | The instruction pieces in force for an agent at a time, each with its version, or one file's text as it was then. |
| `experience_tool_problems` | Optional. The tool calls that failed in every agent's conversations, grouped by what the error says, with counts and examples, and the same call repeated back to back. |
| `experience_tool_patterns` | Optional. Sequences of tool calls that repeat, by tool name and by the shape of the call. |

The habit is overview first, then read, then expand or open only what matters.

`experience_observations_submit` files observations: problems, one per occurrence. An observation never says what to change.
Each one carries one class (`experience_classes_list` lists them; the Learning Applier adds one with `experience_class_add` when
none fits), the ids of the Trace events that show it, and a cluster, an existing one or a new one named by the agent. A
cluster's rank is the number of observations in it (`experience_clusters_list`).

`experience_run_finish` takes the run id and a summary. There is nothing to read to the end first.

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
`experience_classes_list`. `experience_observations_submit` requires `class` and at least one event id. An agent's filing with
`experience_observation_file` may leave `class` out: it is then taken from the observation's `kind` (`owner_complaint`,
`agent_failure` and `tool_problem` have a class of the same name; `tool_pattern` and `other` have none); a class that is given
must exist. Observations filed before classes existed got the class of their kind where it maps one to one; the rest have none.

`experience_conversations`, the report of the owner's conversations that this workflow used before the Trace, and
`experience_message_get`, which opened one entry of it, are retired: their names stay declared in `composition/catalog.py` so
that a role or saved permission map that still names them is valid, and nothing handles them. `trace_open` opens an event whole.

## What agents file themselves

Any agent adds to the same queue with `experience_observation_file`: a rule or correction the owner gave on how work is
done, a lesson from a mistake of its own, a tool that failed or misled it. The agent says what happened and what should
hold from now on, and does not work out which instruction, skill or tool should change: that is the review's work. The
point is filed at once, outside any run, and changes nothing by itself.

A rule the owner gave (kind `owner_complaint`) also gets a card for the owner, created in the same transaction: an
operation Signoff of `experience_rule_check` titled "Approve proposed learning". It shows a notice line (which agent filed it, that
it is already in the queue, that no instruction changes until the weekly review), the rule as filed as its one editable
field, and whom it applies to, with the email Signoff's footer (note, Reject, Approve). It checks the agent's wording
only. Approving marks the rule `approved` (`owner_check`), with the owner's text if the owner edited it. Rejecting, with
or without a note, deletes the rule, and the note goes to the filing agent like every decision on its own Signoff; a rule
a delta proposal already names is marked `rejected` instead. With no answer it stays `unchecked`. Every other kind gets
no card. The filing result tells the agent the owner was asked, so the agent does not ask again in chat. The operation
is the host's own: it is always held for the owner, offered to no agent and refused over agent MCP, and only the filing
stages it. A rejection or an edit the Signoff observer missed is followed by `settle_checks` on the inbox reconcile pass.

What agents file is kept under one standing cluster, "Filed by agents" (`AGENTS_CLUSTER`), which the first filing makes.
It is unsorted and states no one problem, so a delta proposal links the observations in it and is refused when it names
the cluster. Each observation shows who filed it (`filed_by`); one an agent filed itself has no `run_id`. The same agent
files the same text once.

This is the third of the three places an agent records what lasts. Work (what the owner wants done or decided for one
Task or Project) is the Task and its timeline, and Context is a fact about a person, a company or the world; the
coordinator files both directly, with no Signoff from the owner. Only a point about how agents work comes here.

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

- Every run starts in a fresh conversation: the agent's idle conversation is closed and a new one opened whose first
  message names the run.
- One run at a time. A run that comes due while another is running waits until that one is finished.
- A run ends when the agent calls `experience_run_finish`. A run whose conversation ended without it is started once
  more, then given up as `abandoned`. The next extraction reads from the end of the last finished one, at most seven
  days back.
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

The host policy (`composition/policy.py`, `_experience`) gives `experience_observation_file` to every agent, always holds
`experience_rule_check` for the owner, and gives the tools of
a run to the Learning Applier alone, and the reads (`experience_run_get`, `experience_run_request`,
`experience_clusters_list`, `experience_cluster_get`, `agentic_delta_proposals_list`, `agentic_delta_proposal_get`) to the
Learning Applier and Ordubashy. The owner reads the
same through the dashboard: the Overseer's Changes view has Delta proposals, Observations and Runs. A proposal's page
shows its approval request and its thread in place, so the owner decides and talks there.

## Tables

`experience_runs`, `experience_clusters`, `experience_observations`, `agentic_delta_proposals`,
`agentic_delta_proposal_links` (`experience/schema.py`; added to an existing store by `migration/experience.py`). The owner's
check of a rule (`owner_check`, `check_signoff_id`, `checked_at` on `experience_observations`) is added to an existing
store by the `rule_checks` step of the ordered upgrade (`migration/upgrade.py`, `migration/rule_checks.py`). The target of
a delta proposal (`target_kind`, `target_name` on `agentic_delta_proposals`) is added by the `delta_proposal_targets` step
(`migration/delta_proposal_targets.py`): two nullable columns added with `ALTER TABLE`, which leaves every stored row as it
was. Reverting drops them and refuses while any proposal has a target unless told to discard them. A build with this
step refuses a store that has not taken it, so `python -m qorqut.migration.upgrade apply` runs before the build starts.
