# Workflow runs

A workflow run is one run of a saved workflow by one agent. The workflow is an entry of the instruction store (a
`workflow` entry with its steps, its arguments, its optional `run` block and its optional output schema); the run is a
record of the host. The owner or Ordubashy asks for it, or a schedule makes it. It waits its turn, starts in the agent's
current conversation or in a fresh one, and the agent finishes it with a summary and the output. The code is in
`qorqut-code/app/qorqut/workflow_runs/`.

**A run is a session.** Ordubashy starts a run with `sessions_start` (`workflow` + `arguments`, no brief needed) and
a schedule starts one with a session schedule (`schedules_session_set`). The session is the run's agent: `workflow_runs.agent_id`
is the session's id (so is the run's id), its toolkits are the workflow's package plus what Ordubashy adds, and its kickoff
text (`<qorqut-workflow>`, naming `workflow_run_get`, `workflow_step_done` and `workflow_run_finish`) is its brief. The run row is
written with the session (`queued`, no engine run); the outside pass starts the engine run, and the session opens only once it
exists (`sessions/store.py::queued`). The run becomes `running` when the session opens. `workflow_run_finish` reports a `done`
update to Ordubashy and ends the session; a cancelled or ended session abandons its run; a run the engine refuses ends its session
(`crashed`, reason `refused`) and pauses its schedule. A run of a session has no queue, no choice of agent, no `current` session and
no "no Task in progress" gate. `workflow_run_request` and the queue, `current`/`fresh` and take-up-work paths below remain only for the
Learning Applier's own runs.

The steps of a run belong to the workflow engine (`qorqut-agentic/docs/WORKFLOWS.md`). The host starts the engine run when
the run is made, under one fixed host actor (`workflow-runs`), and
the agent acts on the steps only through host operations, which go through the host's step runner
(`agents/step_runner.py`): see
[Working the steps](#working-the-steps). The rest of this document is everything around them.

## States

| State | Meaning |
| --- | --- |
| `queued` | Waiting for its turn. A run made by a schedule is also queued while its engine run has not been started. |
| `running` | The agent is working it. |
| `done` | The agent finished it with `workflow_run_finish`. |
| `abandoned` | A run in a fresh conversation whose conversation could not be started three times, or ended before the run was finished twice; or a scheduled run the workflow engine refused to start. |
| `cancelled` | The owner or Ordubashy cancelled it. |

The agent has **one running workflow run at a time**. A queued run waits while its agent has a running one, of either
session. The agent that is the Learning Applier also has at most one running run across its two scheduled experience
workflows and its workflow runs, because they go through one driver (below).

## Who may do what

* **Asking for runs and keeping schedules:** the installation owner, and the configured Ordubashy in person (no delegated
  identity). The run tools are `workflow_run_request`, `workflow_runs_list` and `workflow_run_cancel`; schedule tools are
  `schedules_session_set` (sign-off required for Ordubashy, direct for the owner), `schedules_pause`, `schedules_remove`,
  `schedules_list`, `schedules_get` and `schedules_history` (the `workflow_schedule_*` names are gone). The host's policy allows them to
  the role `ordubashy` and denies every other role, whatever a role file or an override says; each handler proves the
  identity again (`access.requester`). The owner reaches them through the dashboard's operation endpoint.
* **Who can be given a run:** a session (role `session`) or the Learning Applier's holder. Never Ordubashy or a permanent
  worker; `workflow_run_request` is for the Learning Applier alone.
* **The run's agent** reads its run with `workflow_run_get`, works its steps (`workflow_step_done`, `workflow_run_supply`) and
  finishes it with `workflow_run_finish`. A run is read, worked and finished by its own agent only. The owner and Ordubashy read
  any run by id. Policy allows `workflow_run_get` and `workflow_run_finish` to `ordubashy` and
  `learning-applier`. Ordubashy is allowed `workflow_run_finish` so that a session he starts can hold it: no session he
  starts may hold a tool beyond his own mode. The handler still lets only the run's own agent finish it,
  and tells him and the owner so in plain words. `workflow_run_finish` is an agent's tool only and is not offered to the
  dashboard.
* **The lead** is the configured Ordubashy in person (no delegated identity) or the owner. The lead may also mark a step done and
  give arguments, and alone confirms and skips steps (`workflow_step_confirm`, `workflow_step_skip`). Policy allows
  `workflow_step_done` and `workflow_run_supply` to `ordubashy` and `learning-applier`, and the two decisions to
  `ordubashy` only; the owner reaches all four through the dashboard's operation endpoint.

## Asking for a run

`workflow_run_request` takes the workflow (`package-id/entry-id`), the agent, the arguments the workflow takes before it
starts, and optionally the session. The workflow must be a valid workflow entry that is available under the selection the
host gives that agent (the packages the agent may use). The engine run is started at once, outside the database's write
transaction, and the arguments are recorded with the source `run request`. The id of the run, which is also the engine's
operation id, is made from the caller and the idempotency key, so a request that is repeated finds the engine run it
already started and no second one is made.

If the engine run then waits for arguments that must be given before the start, it is cancelled and the request is
refused, naming each missing argument with its prompt. An argument with a default, or one asked for at its own step, does
not hold the start back. A value that breaks an argument's schema is refused with the engine's message. The workflow,
the agent and the arguments are all checked before a run record exists.

Each value of `arguments` is the value itself, or a record `{value, note?, confirmed?}` (an object with `value` and no key
but `note` and `confirmed` is a record; any other object is a value). `confirmed: true` from the requester is the confirmation
an argument the workflow only proposes a default for (`confirm_default`) needs, and `note` says how a derived argument was
derived. A schedule takes the same records and refuses, when it is made, what a request would refuse.

Right after the engine run is started, the request runs the first step's context tools and `started` hooks (see
[The first step](#the-first-step)), so they are there when the agent first reads the run.

The session is the one the request names, or else the workflow's own `run.session` (`current` when it says nothing).

## The two sessions

**Current session.** The run is worked in the agent's own conversation. On the reconcile pass (once a minute) the oldest
queued current run of an agent with no running workflow run becomes `running`, and the agent gets one required inbox
event, `workflow_run_assigned`: the workflow's description, the run id, and the instruction to call `workflow_run_get`.
Nothing else happens: no gate, no conversation is closed or opened, and the record's `conversation_id` stays empty.

**Fresh session.** The run is worked in a conversation opened for it alone. Starting and watching such a run is the
fresh-conversation driver's (`native_chat/fresh_runs.py`); `workflow_runs.runs.WorkflowSource` is the run source the
driver asks about. It is registered on the same driver the experience runs use, so an agent has one running run across
both. Before the driver starts the run:

* **The gate.** A fresh run starts only when the agent has no running workflow run and **no Task in progress**: no Task
  with status `working` that names the agent among its recorded workers. Nothing open means no
  Tasks in progress. The Learning Applier holds no Tasks, so it is never held back by this. A run that waits is asked
  about again on every pass.
* The driver then waits until the agent is switched on, its host answers and its conversation is idle, closes that
  conversation without a handoff, and opens a fresh one whose first message is the kickoff.

The kickoff is wrapped in the `<qorqut-workflow>` tag, so Chat never shows it as the owner's words:

```
Workflow run: <description>
Run: <id>
Workflow: <ref>
Requested by: the owner | Ordubashy | a schedule
<the workflow's run.add text, when it has one>
This is a fresh conversation started for this run alone. Call workflow_run_get to read the run and its first step. ...
```

On a second start of the same run (its first conversation was lost) one more line says so: "This run was started before and
its conversation was lost; continue from the step workflow_run_get shows." The message's key is
`workflow:<run id>:<attempts>`. A run whose start failed three times, or whose conversation was lost twice, is
`abandoned` and its engine run is cancelled.

## Working the steps

The agent works a running run with these operations, all at Global (`workflow_runs/steps.py`). Each proves the caller again in
its handler, refuses a run whose record is not `running`, and answers in the step runner's shapes.

| Tool | Who | What it does |
| --- | --- | --- |
| `workflow_step_done(run_id, step_id, note?, output?, evidence?)` | the run's agent, the lead | Marks a step done, or hands it in when its check is `review` (the lead's call completes or approves it). `output` is any JSON value of at most 64,000 serialized characters and becomes the step's output in the engine: a later step's `from_step` context and a tool check read it. Without `output` the runner records what it records for the step's check. |
| `workflow_step_confirm(run_id, step_id, approved, feedback?)` | the lead | Decides a step that was handed in. `approved: false` needs `feedback`; the step goes back to the agent. |
| `workflow_step_skip(run_id, step_id, reason)` | the lead | Closes a step without doing it. |
| `workflow_run_supply(run_id, arguments)` | the run's agent, the lead | Gives the arguments the workflow asks for at a step, or asks the agent to derive. Each is a value or a record `{value, note?, confirmed?}`; the engine records the source as `run agent` or `run lead`. The engine's refusals are passed on in plain words. |

No operation adds a step to a workflow run. Checks, notices, context and hooks are the step runner's;
the home it is given for a workflow run (`WorkflowRunHome`) says: the title is the workflow's description, the key is
the run's id, the actor is the engine actor above, the engine run is the record's `engine_run_id` (never started by the runner),
there is no project folder (a `file` check looks only in the caller's own agent folder), and the sides are the configured
Ordubashy (coordinator), the run's agent, and the requesting principal when that is an agent, else the coordinator (starter). The runner's refusals and notices that name what a run is made of use the run's own phrases (`steps.WORDS`): a `file` check
is refused as "not in your own agent folder", a check that holds a step sends the agent to "the other steps of this run, or wait", and a
handed-in step that was confirmed or skipped tells it to "go on with the run"; none speaks of a Task or a plan.

**Answers.** A step operation answers `{run_id, steps, next_step, finished, notes?, hint?}`: `steps[i]` is the step's id, text,
state, its `check` kind, `awaiting_review`, `feedback`, `current`, and for the step in hand its `context` (the engine's resolved
sources, cut at 8,000 characters and marked `cut`) and `notes` (the texts its `started` and `returned` hooks handed over);
`next_step` names the step in hand (`null` while it waits for confirmation); `finished` is true when every step is finished;
`notes` at the top are the texts this call's own hooks handed to the caller. The hint says what to do next: the feedback of a
tool check that did not pass, why a check could not run, that a step waits for confirmation or for an argument (naming the
arguments and their prompts), or, when every step is finished, to call `workflow_run_finish` with a summary and the output,
naming the output's description when the workflow gives one. `workflow_run_supply` answers the same part with `supplied`, the
names given, and the arguments still asked for.

**`workflow_run_get`** returns the record, the `workflow` (its description, the text it adds, the output's schema and
description) and the same step part, plus `argument_requests` (`{name, prompt}`) while the engine asks for arguments, and the
finish hint once every step is finished. A lead reads a run in the same way, so Ordubashy sees what awaits his confirmation.

**Arguments asked at a step.** A step is not ready until its argument is given, so nothing of it is run until then: its context
tools and `started` hooks run when the argument has been supplied (`workflow_run_supply` begins the step in hand), and a tool
then sees the argument. A call that works the step is refused naming what it waits for.

**Notices.** A step handed in for review tells the coordinator by a `workflow_step_submitted` event, and the agent is told of the
decision by `workflow_step_approved`, `workflow_step_returned` or `workflow_step_skipped`. The notice of a step sent back
names the step, then gives the feedback and leaves the step's text out, so that the feedback has the room of an inbox summary (500
characters); a feedback that is cut ends the summary with "The feedback is cut short; `workflow_run_get` shows it in full." The coordinator is told
to decide with `workflow_step_confirm`. A step that is decided or skipped settles what told the coordinator it waited,
and so does cancelling the run. Hook texts reach an agent that is not the caller by `workflow_step_note`.

### The first step

The engine run of a workflow run exists from the request, so the request
(in its outside stage) and the outside pass that starts a scheduled run's engine run begin the first step: they run its `context`
tool sources, then its `started` hooks (`StepRunner.begin_current`). That is idempotent: what was recorded is looked up first, so a
repeat runs nothing again. A `notify` action of those hooks is written as an inbox event (to the agent, the coordinator or the
starter; never to the requester), a text is recorded as step data and the agent reads it as a note of the step in hand with
`workflow_run_get`, not as an inbox event: the run may still be waiting for its turn. The first step action does not begin the
step again (`Home.begins`). A step that could not be begun, because the workflow store was busy, is begun by the call that works it.

## Finishing

`workflow_run_finish` takes the run, a summary (at most 4,000 characters) and the output. The run must be `running` and its
agent must be the caller. Every step of the engine run must be finished (completed or skipped); otherwise the call is
refused, naming the unfinished steps (a step that waits for confirmation is not finished). The output is recorded on the engine run (`set_output`) and checked against the
workflow's output schema: a value that does not match is refused with the validation message. The record becomes `done`
with `result_json` `{summary, output}`. The configured coordinator gets one required inbox event,
`workflow_run_finished`, naming the workflow, the agent and the summary cut to the inbox's summary limit; a coordinator who
finishes the run himself is not told.

## After a fresh run

When a fresh run is `done`, `cancelled` or `abandoned` and the agent is idle in the run's conversation, the conversation is
closed and a fresh one is opened whose first message is the fixed line the managed runtime starts agents with: "Take up your
work: read your Todo and inbox and continue." This clears the agent's context after the run. It is asked only when the agent
has no running run and no waiting run that can start now (a start replaces the conversation anyway), and never while the agent
has a Task in progress. The record's `closed_at` is set once the replacement opened, so it is done once. A finished run whose
conversation is already gone, or is not the one the agent has now, is only marked.

## Cancelling

`workflow_run_cancel` turns a queued or running run into `cancelled`, with an optional reason. Its engine run is cancelled in
the same call when the workflow store is free; otherwise the record is cancelled and the engine pass (below) cancels the engine
run a moment later. The agent gets one required inbox event, `workflow_run_cancelled`, when the run was running, and a step that waited for
confirmation no longer does: what told the coordinator of it is settled.

## Schedules

A schedule is a saved `sessions_start` (title, brief, type, workflow, arguments, toolkits, client, model, effort) and a trigger
(`cron`, `interval` or `once`) with a time zone. `schedules_session_set` makes one, or replaces the one named by `schedule_id`; Ordubashy's
call needs an owner card (its preview says agent type, brief or workflow, inputs, toolkits, model and when), and the card is the only
approval: a run starts with no Signoff. Pause, resume and remove take effect at once and leave a to-read card. A replaced or resumed
schedule resets its slot cursor (`next_at` and `last_slot` set to `NULL`).

On the reconcile pass (`schedules/engine.py`, handler `handlers/session.py`), each active schedule takes the latest time at or before now:

* **First look** (no `last_slot`): the time is recorded and nothing starts, unless it is within the last hour, in which case it runs.
* **Later:** a time newer than `last_slot` inserts one queued session (and the run of its workflow), unless a session of this schedule has not
  ended; then the time is recorded as `skipped_overlap`.
* A saved start that is no longer valid (type gone, toolkit no longer allowed) pauses the schedule with the reason, and the coordinator gets one
  inbox event, `schedule_paused`. A workflow that is gone is found when the engine run is started: the run is abandoned, its session ends
  as refused, and the schedule is paused the same way.

The migration `session_schedules` turns the earlier `workflow` schedules into `session` schedules (type `general`, toolkit = the workflow's
package, the old agent kept in `legacy_ref` so a revert restores them).

## Inbox events

All of source `workflow_runs`, required for the one agent they are about, and seen by nobody else
(`workflow_runs/inbox.py`, `HostInbox.event_visible`): `workflow_run_assigned` (to the agent, a current run began),
`workflow_run_cancelled` (to the agent, its running run was cancelled), `workflow_run_finished` (to the coordinator) and
`schedule_paused` (to the coordinator).

The step runner writes the events of working the steps with a `workflow_` prefix:
`workflow_step_started`, `workflow_step_done`, `workflow_step_submitted`, `workflow_step_approved`, `workflow_step_returned`,
`workflow_step_skipped` and `workflow_step_note` (a text a hook handed to the agent when the caller was not the agent). Each is
required for the principals the runner names, is seen only by them, and carries a marker in its visibility (`plan_notice`,
`plan_operation`, `plan_step`) so that each notice is told once.

## The tables

`workflow_runs` (one row per run): `id`, `workflow_ref`, `description` (the workflow's description when the run was made),
`agent_id`, `session` (`current` or `fresh`), `state`, `requested_by` (a principal id, empty for a schedule),
`requested_kind` (`owner`, `coordinator` or `schedule`), `schedule_id`, `arguments_json`, `engine_run_id`,
`engine_settled_at`, `conversation_id`, `attempts`, `queued_at`, `started_at`, `seen_at`, `finished_at`, `closed_at`,
`result_json` (`summary` and `output`, or `reason` and `code`).

`workflow_schedules`: `id`, `workflow_ref`, `agent_id`, `cron`, `timezone`, `arguments_json`, `status` (`active` or `paused`),
`paused_reason`, `last_slot`, `created_by`, `created_at`, `updated_at`.

Both are contributed by `workflow_runs/schema.py`, classified private in the operations history, and added to the offline
upgrade chain as the state `workflow_runs` (`migration/workflow_runs.py`), which starts them empty and can be reverted.
