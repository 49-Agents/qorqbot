# A delegated Task's plan and the step runner

A Task handed to a worker with `tasks_delegate` may carry a plan: the ordered steps the worker follows. The Task holds the
plan as it was handed over (`plan`). Where the work stands on it lives in the workflow engine, as a plan run that the
host starts on the first step action, under a key made from the Task and its plan (`plan_key` in
`qorqut-code/app/qorqut/agents/task_plans.py`). A step action never writes the Task record.

## The four step operations

| Tool | Who | What it does |
| --- | --- | --- |
| `tasks_step_done(task_id, step_id, note?, evidence?)` | the Task's worker, the coordinator, the owner | Marks a step done, or hands it in when its check is `review`. |
| `tasks_step_add(task_id, text, after?, notify?, check?, context?, hooks?)` | the same | Adds a step after `after` (default: the end). |
| `tasks_step_skip(task_id, step_id, reason)` | the coordinator, the owner | Closes a step without doing it. Refused while the step's check tool runs, as long as nobody has settled its receipt and the process that started it is alive or nobody can tell whether it is. Once that process is gone, the skip is accepted and says that the tool may have run. After a hard stop of Qorqut the tool itself may still be running, with no time limit, so look at its work before you go on. |
| `tasks_step_confirm(task_id, step_id, approved, feedback?)` | the coordinator, the owner | Decides a step that waits for confirmation. |

Each answers `{task_id, plan_steps, next_step, plan_finished, hint?}`. `plan_steps` lists every step with its state, the
current one marked; `next_step` names the step in hand (`null` while it waits for confirmation). `tasks_get` shows the step
in hand with counts of the rest (`plan`); `response_detail="full"` returns the same `plan_steps`.

## A step

A plan step is its text (at most 1000 characters), or an object with `text` and any of the four step fields. A plan has at
most 30 steps, and a step object with all its fields at most 4000 serialized characters. The fields are the workflow
engine's (`qorqut-agentic/docs/WORKFLOWS.md`, "Step fields"); the Task layer restates their rules in
`qorqut_operations/tasks/types.py`.

| Field | Meaning |
| --- | --- |
| `notify` | `start`, `done` or `both`: tell the coordinator when the step becomes the step in hand, when it is finished, or both. The first step's start and a step added as the current one are not announced. |
| `check` | What finishes the step besides the worker's word: `review` (the coordinator or the owner confirms), `signoff`, `task`, `file` (looked up when the step is marked done), or `{kind: tool, tool: package-id/entry-id}` (the engine runs that package tool; the step is finished only when it passes). |
| `context` | Up to eight sources handed over with the step when it becomes the step in hand: `{ref}` (a saved text, frozen when the run starts), `{from_step}` (an earlier step, `s1`, `s2`, ..., by its place in the plan: its note and output), `{tool}` (a package tool, run once when the step becomes the step in hand). |
| `hooks` | Actions run when something happens to the step, by event: `started`, `done`, `submitted`, `approved`, `returned`, `skipped`; up to five per event, in order. `{text}`, `{text_ref}` and `{tool}` hand text to the worker (a tool's answer counts when it is an object with a `text`); `{notify: coordinator\|agent\|starter}` sends one inbox event. An action that fails is recorded and never blocks the step or the other actions. |

A plan that names an entry of the instruction store (a tool check, a context `ref` or `tool`, a hook `text_ref` or `tool`)
is checked when it is written: the entries must resolve under the catalog selection the host gives the Task's first
recorded worker, or the coordinator when the Task has no worker. A reference that does not resolve refuses the hand-over with
the engine's message (`Workflows.check_plan`).

A tool check can be cut short, for example when the process ends. The engine's rules are in
`qorqut-agentic/docs/WORKFLOWS.md`, "Completion and verification":

- While the check is open, the identical `tasks_step_done` (same caller, step, note and evidence) takes it up again. The
  tool runs only when the check has no receipt. Another note or caller is refused as not ready.
- When two identical calls overlap and one closes the check, the other starts nothing. Its answer is about the step as it
  is by then: unfinished, already completed or skipped, or marked done again by another call.
- When the outcome is unknown, the step stays unfinished and the tool is not run again. Only the agent or owner whose check
  it was, while still allowed on the Task, is given the invocation id and how to settle it; a workflow run gives no id.
  If that answer was lost, the next call is refused without the id, and the coordinator skips the step.
- Until the receipt is reconciled, a new check is refused. Reconciliation does not finish the step: a new
  `tasks_step_done` after it checks the step again. If the check is still open, the identical call first closes it,
  without running the tool.
- A skip is refused while the step's check tool runs, as long as nobody has settled its receipt and the process that
  started it is alive or nobody can tell whether it is. Once that process is gone, the skip is accepted and says that the
  tool may have run. After a hard stop of Qorqut the tool itself may still be running, with no time limit, so look at its
  work before you go on.
- A refused skip stores nothing and may be repeated once the check has ended (`qorqut-agentic/docs/WORKFLOWS.md`, "A check
  that does not end by itself", if it never ends). Otherwise the skip closes the open check. A skipped step never counts as
  verified.

What the worker sees: the step in hand (`next_step` and its `plan_steps` entry; the compact `tasks_get` keeps it as
`plan.current`) carries `context`, the
engine's resolved sources, each text or value cut at 8000 characters and marked `cut`, and `notes`, the texts its `started`
and `returned` hooks handed over. An answer also carries a top-level `notes` list, `{step_id, event, text}` for each text
the call's own hooks handed to the caller, also for a step that is no longer in hand. When the caller is not on the worker's
side, such a text reaches the worker by an inbox event of the kind `plan_step_note`.

An older plan run that kept `notify` and `check` in the steps' metadata still works: a step's fields are read from the step
and, when it has none, from its metadata, and a run that exists is never started again.

## The step runner

What is the same for any run of the engine that the host owns lives in `qorqut-code/app/qorqut/agents/step_runner.py`; a
Task's plan is its first user, and a workflow run ([WORKFLOW-RUNS.md](WORKFLOW-RUNS.md)) is the second.

A user gives the runner a **home** (`Home`) describing one run:

| Member | What it says |
| --- | --- |
| `title`, `key`, `actor` | What notices call the run, the string engine operation ids are derived from, and the engine actor that owns the run (step data and tools are recorded as it). |
| `project_id`, `record_id` | The project whose folder a `file` check may name a file in; the record a `task` check may not name. A home without a project looks only in the caller's own agent folder. |
| `confirm_tool` | The tool the coordinator is told to decide a step handed in for review with (`tasks_step_confirm` for a Task). |
| `words` | The phrases of the runner's refusals and notices that name what the run is made of: what to go on with while a check holds the step, where a `file` check looks and how a path outside it is refused, how a step whose definition names its Signoff is released, and what to do once a handed-in step was confirmed or skipped, and which tool shows a step's feedback in full (`TASK_WORDS`, a Task's own, which its home leaves alone). A workflow run gives its own, which speak of the run and of no Task or plan. |
| `begins` | Whether the home begins the first step itself when it starts the run (`StepRunner.begin_current`), so that the first action does not. A Task's plan starts with its first action; a workflow run's engine run exists from the request. |
| `open(workflows)`, `read(workflows)` | Start or find the engine run (idempotent; answers the run's view), and read where it stands. |
| `sides(uow)` | `Sides(coordinators, agents, starters)`: the lead side's notice recipients, the agent side who work the steps, and who started the run. |
| `scoped(ctx, arguments, uow)` | The context the `signoff` and `task` checks look up records with. |
| `refusal(error, action, arguments, run=None)` | The engine's refusal as the `DomainError` the caller gets. |
| `announced`, `announce`, `settle` | The writer of inbox events: whether a marker was written, writing one, acknowledging what said a step waits for confirmation. |

`StepRunner.act(home, ctx, action, arguments, lead=..., name=..., fields=...)` carries `done`, `add`, `skip` or `confirm`
through the engine outside any database transaction (the check lookup, the engine call, the step's context tools and hooks)
and answers an `Outcome`. A `done` may carry an `output` (any JSON value): it becomes the step's output in the engine, in place
of the evidence the step's check records, and a tool check is handed it. A Task's operations give none. `StepRunner.apply(home, ctx, outcome, uow)` runs in the write transaction that saves the receipt:
it writes the notices and the inbox events for handed-over texts, once each, and answers the steps, the step in hand and the
top-level `notes`. Who may act, the answer's wording and the hints stay with the user.

A step that is not finished and that the engine does not show as ready (it waits for an argument or for confirmation) is not
begun; `StepRunner.begin_current(home)` begins the step in hand once it is ready and answers what its hooks fired, which
`StepRunner.tell` writes (a `notify` action as an inbox event, a text to an agent who is not the caller). A workflow run uses
both: for its first step when the engine run is started, and after the arguments a step waited for are supplied.

The notice that a step was sent back, and a `notify` hook of `returned`, give the feedback the room: the step's name comes first, then
the feedback, and the step's own text is left out. An inbox event's summary holds 500 characters; a feedback that does not fit is
cut, and the summary then ends by saying where it is in full (`read_in_full` of the home's words: `tasks_get` for a Task's plan,
`workflow_run_get` for a workflow run).

Every inbox event carries a marker (`plan_notice`) made from the engine operation, so an action whose write transaction
failed is told when it is repeated and an action that was told is never told twice. The acting principal is never told.

The runner opens a layer of its own on the service's store, with the local tool runtime the native helper registers
(`qorqut.agentic.client.local_runtime`), so a tool check, a tool context source and a tool hook can run. The service's plain
layer registers no runtime and is not changed.
