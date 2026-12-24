# Workflow runs

A workflow run is one run of a saved workflow by one agent. The workflow is an entry of the instruction store (a
`workflow` entry with its steps, its arguments, its optional `run` block and its optional output schema); the run is a
record of the host. The owner or Ordubashy asks for it, or a schedule makes it. It waits its turn, starts in the agent's
current conversation or in a fresh one, and the agent finishes it with a summary and the output. The code is in
`qorqut-code/app/qorqut/workflow_runs/`.

The steps of a run belong to the workflow engine (`qorqut-agentic/docs/WORKFLOWS.md`). The host starts the engine run when
the run is made, under one fixed host actor (`workflow-runs`), as it does for a Task's plan (`agents/task_plans.py`), and
the agent acts on the steps only through host operations, which go through the host's step runner
(`agents/step_runner.py`, described with the Task plans in [TASK-PLANS.md](TASK-PLANS.md)): see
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
  identity). The tools are `workflow_run_request`, `workflow_runs_list`, `workflow_run_cancel`, `workflow_schedule_set`,
  `workflow_schedule_pause`, `workflow_schedule_remove` and `workflow_schedules_list`. The host's policy allows them to
  the role `ordubashy` and denies every other role, whatever a role file or an override says; each handler proves the
  identity again (`access.requester`). The owner reaches them through the dashboard's operation endpoint.
* **Who can be given a run:** an active permanent worker (role `global-worker`) or the Learning Applier's holder. Never
  Ordubashy: a request or a schedule that names him is refused with a plain message.
* **The run's agent** reads its run with `workflow_run_get`, works its steps (`workflow_step_done`, `workflow_run_supply`) and
  finishes it with `workflow_run_finish`. A run is read, worked and finished by its own agent only. The owner and Ordubashy read
  any run by id. Policy allows `workflow_run_get` and `workflow_run_finish` to `ordubashy`, `global-worker` and
  `learning-applier`. Ordubashy is allowed `workflow_run_finish` so that he can create a worker that holds it: no worker he
  creates may hold a tool beyond his own mode (`agents/operations.py`). The handler still lets only the run's own agent finish it,
  and tells him and the owner so in plain words. `workflow_run_finish` is an agent's tool only and is not offered to the
  dashboard.
* **The lead** is the configured Ordubashy in person (no delegated identity) or the owner. The lead may also mark a step done and
  give arguments, and alone confirms and skips steps (`workflow_step_confirm`, `workflow_step_skip`). Policy allows
  `workflow_step_done` and `workflow_run_supply` to `ordubashy`, `global-worker` and `learning-applier`, and the two decisions to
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

No operation adds a step to a workflow run. Checks, notices, context and hooks are the step runner's and behave as they do on a
Task's plan; the home it is given for a workflow run (`WorkflowRunHome`) says: the title is the workflow's description, the key is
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
decision by `workflow_step_approved`, `workflow_step_returned` or `workflow_step_skipped`, as for a Task. The notice of a step sent back
names the step, then gives the feedback and leaves the step's text out, so that the feedback has the room of an inbox summary (500
characters); a feedback that is cut ends the summary with "The feedback is cut short; `workflow_run_get` shows it in full." The coordinator is told
to decide with `workflow_step_confirm`. A step that is decided or skipped settles what told the coordinator it waited,
and so does cancelling the run. Hook texts reach an agent that is not the caller by `workflow_step_note`.

### The first step

For a Task the plan run starts at the first step action. The engine run of a workflow run exists from the request, so the request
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

A schedule makes runs: a workflow, an agent, a cron of five fields, a time zone (an IANA name, or the owner's own zone when
it names none, resolved as the experience runs resolve it) and the arguments each run is given. `workflow_schedule_set` makes
one, or replaces the one named by `schedule_id`; the workflow, agent and arguments get the same checks as a request, made
against the workflow's definition without starting an engine run. A replaced or resumed schedule is looked at as for the first
time.

On the reconcile pass, at most once a minute, each active schedule takes the latest time at or before now in its zone:

* **First look** (no `last_slot`): the time is recorded and nothing starts, unless it is within the last hour, in which case
  it runs.
* **Later:** a time newer than `last_slot` queues one run (only the latest time missed while the service was down is caught
  up), unless a run of the schedule is still queued or running. The time is recorded either way.
* A schedule whose agent can no longer be given a run is paused, with the reason kept on the schedule (`paused_reason`), and
  the coordinator gets one inbox event, `workflow_schedule_paused`.

A run a schedule makes is a queued record with no engine run: the engine run is started on the engine pass. A schedule's run
takes the workflow's own session, which only the engine run says, so `session` is empty until it is started.

## The two passes

Each part of the work happens where it may:

* `WorkflowRuns.due` runs on the host's inbox reconcile pass, inside its write unit, and does database work only: the
  schedules' times, queuing a scheduled run, pausing a schedule, giving a current run to its agent, and the inbox events. It
  is paced to once a minute and each schedule is looked at in a savepoint of its own, so one that cannot be read never
  stops the others.
* `WorkflowRuns.step` runs on the native Chat backend's pass, outside any unit of work, paced to about once every 20
  seconds, and never raises. It makes the engine calls the other pass cannot, because the engine takes the instruction
  store's lock and that lock must never be waited for inside the database's write transaction:
  * a queued run with no engine run gets one started (its operation id is the run id), and its first step is begun (see
    [The first step](#the-first-step)). A run the engine refuses (the
    workflow is gone or invalid, an argument is missing or wrong) is `abandoned` with the reason, its schedule is paused
    with the same reason, and the coordinator is told once. Until a run has an engine run it cannot start: the current
    promotion and the fresh source skip it.
  * the engine run of every `abandoned` or `cancelled` run is cancelled, once (`engine_settled_at`). A run whose engine run
    is already finished or cancelled is only marked. A `done` run is marked when it is finished.

## Inbox events

All of source `workflow_runs`, required for the one agent they are about, and seen by nobody else
(`workflow_runs/inbox.py`, `HostInbox.event_visible`): `workflow_run_assigned` (to the agent, a current run began),
`workflow_run_cancelled` (to the agent, its running run was cancelled), `workflow_run_finished` (to the coordinator) and
`workflow_schedule_paused` (to the coordinator).

The step runner writes the events of working the steps, named like a Task's plan step events with a `workflow_` prefix:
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
