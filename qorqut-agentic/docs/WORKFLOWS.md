# Persistent workflows

`layer.workflows` implements explicit progress through an authored workflow.
It calls no model, infers no values and schedules no background work. A caller
starts ready steps and submits completion evidence. The host retains identity,
authorization, confirmation and execution policy.

Use the public, lazy cached facade on an explicitly opened layer:

```python
from qorqut_agentic import AgenticLayer

layer = AgenticLayer.open("/absolute/scratch/authored", "/absolute/scratch/runtime")
workflows = layer.workflows
```

Every method below is also a JSON CLI operation prefixed with `workflows.`.
For example, after explicitly importing the synthetic example package:

```sh
printf '%s\n' '{"operation":"workflows.start","arguments":{"ref":"example-project-workflow/landing-page","actor":{"actor_id":"example-owner","actor_kind":"owner"},"operation_id":"example-start"}}' |
  qorqut-agentic --root /absolute/scratch/authored --state /absolute/scratch/runtime
```

Supply `--runtime-config /absolute/scratch/runtime.json` to register a trusted
standalone runtime when a step needs verification; see [interfaces](INTERFACES.md).
Each command opens the same durable store. `workflows.get` retrieves progress
across processes, and retrying an operation ID uses its saved result.

## Public calls

```python
start(ref, actor, arguments=None, selection=None, operation_id=None)
get(run_id)
list(state=None, limit=100, offset=0)
supply_arguments(run_id, arguments, actor, operation_id)
start_step(run_id, step_id, actor, operation_id)
complete_step(run_id, step_id, actor, operation_id,
              completion_note="", output=None)
pause(run_id, actor, operation_id)
resume(run_id, actor, operation_id)
cancel(run_id, actor, operation_id)
```

`actor` has the tool API's `{actor_id, actor_kind}` shape. Successful mutators return
`{run, operation_id}`, and `get` returns `{run}`. `list` returns `{runs, total}`;
its state filter accepts the states below. `limit` is 1–1000 and `offset` is
nonnegative. Start operation IDs are generated when omitted. Supply an explicit
ID when start retry protection is needed. Start IDs have a store-wide namespace;
other operation IDs share a namespace within their run.

Each operation fingerprints its name, actor and request. Reusing an ID for a
different request fails with `operation_conflict`. Matching retries return the
stored result, which is a view at that operation's completion, not the latest
state. Use `get` for current progress. A concurrent retry while verification is
still in flight returns its current view without dispatching a duplicate tool.

## Arguments and readiness

Supplied arguments map names to records:

```json
{
  "product_name": {"value": "Example", "source": "owner-reply"},
  "audience": {"value": "Designers", "source": "owner-reply", "confirmed": true},
  "primary_keyword": {"value": "example", "source": "brief", "note": "Derived from the accepted brief"}
}
```

Unknown fields and argument names are rejected. Values must match their authored
JSON Schemas. Sources are nonempty attribution strings, not authorization.

| Acquisition | Behavior |
| --- | --- |
| `default` | Fill the validated default unless explicitly supplied; source is `default`, confirmation is false. |
| `ask_before_start` | Request the missing value before any step is ready. |
| `ask_at_step` | Request the value when the owning step's dependencies complete. |
| `confirm_default` | Propose the authored default; supplied records require literal `confirmed: true`. |
| `derive` | Require a supplied value with a nonempty derivation note. No inference runs inside the library. |

Missing global values gate all steps. Missing local values gate their owning
step, leaving independent ready steps available. `ask_before_start` always gates
initial progress even when its definition names an owning step. Global requests
appear immediately; local requests appear when the step's dependencies are done.

Starting a step or reserving its first completion attempt atomically locks all
resolved global arguments and that step's local values. Arguments owned by other
steps remain editable until consumed. A changed locked value is `state_conflict`.
An identical canonical JSON value is a no-op preserving its original provenance,
confirmation and timestamp. JSON booleans differ from numbers. Failed verification
does not unlock consumed input; correcting it requires a new run.

The library records explicit confirmation but does not verify who supplied it.
The host must establish whether a response actually came from the owner.

## Run views, snapshots and controls

A view contains `run_id`, `workflow_ref`, `workflow_revision`, `state`, `actor`,
timestamps, argument records, `steps`, `ready_steps`, `argument_requests`, and
ordered durable `events`, and the run's `run`, `output_schema`, `output_description`,
`output` and `output_summary` (see [Run block and output](#run-block-and-output)). Each ready
step includes `step_id`, frozen instructions, current argument values and its
resolved `context` (see [Step fields](#step-fields)). A step exposes
pending/active/completed state, verification state, instructions and reference
revisions, completion note/output, start/completion attribution and all
attempts, and its `check`, `notify`, `context`, `hooks` and recorded `data`.

| Run state | Meaning |
| --- | --- |
| `waiting_arguments` | Global or before-start values are unresolved. |
| `running` | Explicit step progress is allowed. Some local arguments may still be missing. |
| `paused` | No new arguments, steps or completions are accepted. |
| `completed` | Every step completed or skipped. |
| `cancelled` | Terminal cancellation; further progress is rejected. |

A run snapshots its workflow definition and referenced instruction bodies and
revisions at start. Later catalog edits affect future runs. Verifier definition
and code/resource revisions are pinned too: changed verification code yields a
blocked attempt with `revision_conflict`, rather than silently running new code.
The texts and tools named by step fields and the run block are frozen the same way.
Invalid dependencies, cycles and references prevent start. SQLite transactions
serialize competing argument changes and step progress; all state survives reopen.

`start_step` requires pending state and readiness. `complete_step` accepts a
ready pending or active step. Dependencies are satisfied only by completed steps.
Ready steps can proceed independently. `pause` requires a running/waiting run,
`resume` requires pause, and `cancel` accepts running/waiting/paused runs.

## Completion and verification

With no configured verifier, completion is **declared**, never verified. A
`check: {kind: tool, tool: <ref>}` is a verifier written another way: the two
mean the same, a view returns both spellings, and a run stored before `check`
existed reads its `verifier` as that tool check. The other check kinds are the
host's to look up; the engine stores them and `{kind: review}` is the one it
has calls for (`submit_step` and `review_step`). With a verifier, an attempt is
persisted before calling the tool with:

```json
{"run_id":"...", "step_id":"...", "arguments":{}, "output":{}, "completion_note":"..."}
```

Only `{passed: true, feedback: string}` can complete a verified step. A false
verdict stores feedback and leaves the step incomplete. Tool/schema errors,
missing tools/runtimes, revision conflicts, unusable/deep output, crashes and
timeouts leave it blocked. Pending authoring recovery prevents new verifier
dispatch and is recorded as the `recovery_required` underlying cause.
No failure falls back to declared completion. A blocked completion first commits
the incomplete step and its attempt, then raises `VerificationBlockedError`
(`code: verification_blocked`) outside the state transaction. Its details are:

```text
{run: <persisted run view>, operation_id: <caller ID>,
 reason: <underlying code>, attempt_recorded: true}
```

The underlying cause and receipt remain in attempt `status`, `feedback`,
`block_reason` and `details`. A valid false verdict returns an ordinary result
with failed verification; it is not an infrastructure error. The JSON CLI can
use its ordinary error envelope for `verification_blocked`.

Attempts contain their operation and invocation IDs, actor, submitted note and
output, timestamps, verdict and bounded receipt diagnostics. The deterministic
invocation ID lets an interrupted completion reuse its stored tool receipt after
reopen. In-flight receipts remain pending; indeterminate or reconciled receipts
cannot imply successful verification. Retrying the old finalized operation raises
the same saved exception, code and details.

An attempt stays `verifying` until its outcome is recorded, and until then a
completion under a new operation ID is refused. If its call was cut short, the
identical `complete_step` (same operation ID, actor and request) takes
it up again and goes by the receipt. A receipt read as `in_flight` becomes
`indeterminate` once its process is known to be gone.

| Receipt | The repeated call |
| --- | --- |
| none | Runs the tool, unless the run was paused or cancelled (`control_changed`) or the step skipped (`step_skipped`) since. |
| `succeeded` | Records the saved verdict without running the tool again. |
| `failed` | Is blocked with the receipt's failure code. |
| `indeterminate` | Is blocked with `indeterminate`; the tool is not run again. |
| `reconciled` | Is blocked with the receipt's failure code, or else `reconciled`; the tool is not run again. |
| `in_flight` | Returns the current view and leaves the check to its process. |

Identical calls may overlap. The tool is started by at most one of them, and only
while the attempt is `verifying`. A call that fails before there is a receipt
closes the attempt; the others then start nothing and raise the same saved
exception. A call that fails after another one saved the receipt goes by that
receipt, as in the table.

While the receipt of an earlier check of the step is `in_flight` or
`indeterminate`, a completion under a new operation ID is refused with
`state_conflict`: the tool may have had its effect. Reconcile the effect through
the tool API or skip the step. Reconciliation does not verify the step; only a
new completion after it can, and it runs the tool again. If the attempt is still
`verifying`, first repeat its identical call, which closes it without running the
tool.

A pause or cancel during verification is detected using the recorded control-event
generation, including a pause followed by resume before the tool returns. The
actual verdict and receipt remain in the attempt, but it is blocked with
`control_changed`, the step stays incomplete, and `verification_blocked` is raised
with that underlying reason. Current control state is never
overwritten. After resume, a new completion ID can verify again. Cancellation is
terminal. A pause cannot undo a verifier's already executed external effects.

### A check that does not end by itself

A receipt stays `in_flight` when nobody can tell whether its process is gone, for
example after a crash during a check followed by a change of the computer's name
or a move of the store to another computer. In a Qorqut installation, marking the
step done and skipping it are then both refused (`s1` is the step's ID):

```text
The plan refused this change: step 's1' is not ready
The plan refused this change: step 's1' is being verified; it can be skipped once its check has ended
```

A workflow run's answers begin with `The run refused this change:` instead. The
same answers are given while a check really runs. The person who owns the
computer ends a stuck check:

1. Make sure that the old tool is no longer running, also on the old computer if
   the store was moved. If you cannot be sure, do not reconcile.
2. Find the run, then read the `verifying` attempt's `invocation_id` and `actor`.
   `<operations>` is the installation's operations folder. Use `paused` as the
   state for a paused run.

   ```sh
   printf '%s\n' '{"operation":"workflows.list","arguments":{"state":"running"}}' |
     qorqut-agentic --root <operations>/agentic --state <operations>/.runtime/agentic
   printf '%s\n' '{"operation":"workflows.get","arguments":{"run_id":"<run_id>"}}' |
     qorqut-agentic --root <operations>/agentic --state <operations>/.runtime/agentic
   ```

3. Reconcile the receipt. Use `effect_confirmed` when you have established that
   the tool's effect happened, and `no_effect_confirmed` when you have
   established that it did not.

   ```sh
   printf '%s\n' '{"operation":"tools.reconcile","arguments":{"invocation_id":"<invocation_id>","resolution":"no_effect_confirmed","note":"<who did this and why>","actor":{"actor_id":"<actor_id>","actor_kind":"<actor_kind>"}}}' |
     qorqut-agentic --root <operations>/agentic --state <operations>/.runtime/agentic
   ```

   `actor` must be the one recorded on the receipt, so the record shows that actor
   as the one who reconciled, not you. Say in `note` who did it and why.
4. Skip the step, or have it checked again: the same caller marks it done with the
   same note, evidence and output, which closes the old attempt without running
   the tool, and then marks it done once more, which runs the tool. It runs after
   either resolution, so skip the step if running it again would repeat an effect.

## Run block and output

A definition may carry `run` and `output` (see [file formats](FILE-FORMATS.md)).
The engine stores and returns them; it never acts on them.

- The view's `run` is `{session, add?, add_ref?}`: `session` is `current` when the
  definition does not say, and `add` is the text to add to the run's first
  message, resolved from the frozen entry when the definition used `add_ref`.
  Every run has this block, plan runs with the default session only.
- `output_schema` is the schema a result must match, or `null`, and
  `output_description` the `description` its `output` block carries, or `null`
  (the schema and the description are as frozen when the run started); `output`
  and `output_summary` are the recorded result and its summary, `null` and `""`
  until one is recorded. The event `output_recorded` carries them.

```python
set_output(run_id, actor, operation_id, output, summary="")
```

`set_output` records the result of a run, once. It is allowed only when the run
is completed (every step completed or skipped); any other state is
`state_conflict`, as is a second result under another operation ID. `summary`
is text of at most 4000 characters. When the workflow has an `output.schema`
the value must match it, else `invalid_request` with the validation message and
the issues in its details; a plan run has no schema and accepts any JSON value.
The same operation ID with the same request returns the stored result.

## Step fields

A step of a saved workflow or a plan carries `check`, `notify`, `context` and
`hooks` when it declares them. The view returns each on every step: `check` (a
`verifier` shows as its tool check, no check is `null`), `notify` (`null` when
absent), `context` as declared (`[]` when absent), `hooks` (`{}` when absent) and
`data`. In `hooks`, an action `{text_ref: ref}` also carries the frozen `text`.

When the run starts, the engine freezes the text of every `ref`, `text_ref` and
`add_ref` with its revision, and pins the definition and code revision of every
tool a `check`, `context` source or hook names, as it does for instructions and
verifiers. Later edits to the entries affect later runs only. A plan that names
an entry it cannot use (missing, of the wrong kind, or outside its selection) is
an `invalid_request`.

A **ready** step in `ready_steps` adds `context`, the resolved sources in
declared order:

| Source | Resolved as |
| --- | --- |
| `{ref}` | `{source: "ref", ref, text}`, the frozen text. |
| `{from_step}` | `{source: "step", step_id, note, output}`, the completion note and output of that step (its reason and `null` when it was skipped). |
| `{tool}` | `{source: "tool", tool, state, value?, error?}`. `state` is `pending` until a result was recorded for it, then `recorded` (with `value`) or `failed` (with `error`); the latest record for that source decides. |

The engine runs no hook: hooks are declared actions that the host performs when
the event happens, and a failing hook never blocks a step. What the host did or
learned is recorded as step data.

## Step data and tools run for a step

```python
record_step_data(run_id, step_id, actor, operation_id, kind, data)
run_step_tool(run_id, step_id, actor, operation_id, where)
```

`record_step_data` appends the event `step_data` with `{operation_id, step_id,
kind, data}`. `kind` is `context` or `hook`; `data` is a JSON object of at most
64,000 serialized characters. Any step of the run may take data, finished or not,
while the run is running or completed; a paused or cancelled run is refused with
`state_conflict`. A step's records come back in order as its `data`, each
`{kind, data, at, actor}`. Recording never changes a step's state. A context
record the host writes by hand uses the shape below, so the step's `context`
reads it.

`run_step_tool` runs one package tool a step names and records what it
answered. `where` is `{"context": index}` for the `index`th context source or
`{"hook": event, "action": index}` for a hook action, and must name a tool of the
step, else `invalid_request`. The tool is the one pinned when the run started
and is called through the tool API with an invocation ID derived from the run and
the operation ID. Its input is

```text
{run_id, step_id, purpose: "context" | "hook", event?, arguments,
 output?, outputs}
```

where `arguments` are the run's argument values, `output` is the step's own
output when it has one (the completed output, or else its latest attempt's) and
`outputs` maps each finished step this step depends on, directly or through other
steps, to its output. The result is recorded with `step_data`, as
`{index, tool, value}` for context or `{event, action, tool, value}` for a hook;
when the tool fails, with `error: {code, message}` in place of `value`. A tool
failure (a refusal such as `revision_conflict` or `runtime_unavailable`, a failed
receipt, or an answer longer than the 64,000-character data limit, which reads
`limit_exceeded`) is the recorded data and is never raised, and the step's state
never changes. The call raises only for a wrong request or a run that does not
take data. A repeated call under the same operation ID returns the stored result
and does not run the tool again, even after an interruption: a retry reads the
tool's receipt first.

## Plan runs

A plan run has no catalog entry. The host hands over an ordered list of step
instructions and the run is stored like any other, with `workflow_ref` set to
`task-plan` (no slash, so it can never name a catalog entry):

- `start_plan(steps, actor, origin, operation_id, selection=None)` starts it.
  Steps get the IDs `s1`, `s2`, ... and each depends on the one before. `origin`
  names the host record the plan belongs to and is only stored. The operation ID
  is the host's key for the run: the same steps under the same ID return the
  same run. A step is its instruction text, or an object with `instructions` and
  any of `meta` (see below) and the step fields `check`, `notify`, `context` and
  `hooks`, written as in a saved workflow (see [Plan steps with fields](#plan-steps-with-fields)).
- `plan_run(operation_id)` returns that run as it stands now, or `None` before
  it was started. It only reads.
- `check_plan(steps, selection=None)` checks a list of step items as `start_plan`
  would, and starts nothing: the items are validated and the entries they name are
  looked up in the catalog under `selection`, with the same rules and the same
  `invalid_request` refusals. It writes and freezes nothing and returns nothing
  on success. A host uses it to refuse a plan when the plan is written, not when
  its first step is worked.
- `add_step(run_id, instructions, actor, operation_id, after=None, meta=None, *,
  check=None, notify=None, context=None, hooks=None, selection=None)` adds one step
  to a running plan, right after `after` (default: after the last step). The step
  that followed `after` then follows the new one, so it must still be pending.
  Step IDs are never reused. `meta` is the new step's metadata; the other
  arguments are its step fields. Adding a step is the one step call that only a
  plan run takes.
- `skip_step(run_id, step_id, actor, operation_id, reason)` closes an unfinished
  step without doing it. The step's state becomes `skipped`, with the reason as
  its completion note and the actor as who closed it.
- `submit_step(run_id, step_id, actor, operation_id, note="", output=None)`
  hands a step in for review instead of completing it.
- `review_step(run_id, step_id, actor, operation_id, passed, feedback="")`
  decides on a submitted step.

`skip_step`, `submit_step` and `review_step` work on a run started from a
catalog entry exactly as on a plan run. Each of these returns
`{run, operation_id}` and is idempotent under its operation ID, like the other
progress calls.

`skip_step` is refused with `state_conflict` while the receipt of the step's open
check is `in_flight`, so the tool may still be running. Nothing is stored, and the
same request may be repeated once the check has ended. Otherwise the skip closes
an open check: its attempt becomes `blocked` with `step_skipped` (or
`control_changed` after a pause since the attempt began), keeps its receipt and
any verdict, and never starts the tool. A skipped step never counts as verified.
When a check of the step may have run its tool with an unknown outcome, the
receipt stays unresolved and the `step_skipped` event carries `unresolved: true`.

A step that an older version skipped while its check was open stays skipped. The
late completion records its outcome on the attempt only and raises
`verification_blocked` with `step_skipped`, or with `control_changed` when that
skip finished the run.

### Step metadata

A plan step may carry `meta`, a JSON object that belongs to the host: for
example whom to tell when the step is done, or a check the host runs itself.
The engine stores it in the run's snapshot and returns it as `meta` on the step
in the run view. It never reads it. The only rules are that it is an object of
JSON values and serializes to at most 2000 characters. A step without metadata,
or with an empty object, has no `meta` key. Metadata is part of the request, so
the same operation ID with different metadata is a conflict; a plan made only of
text is stored and fingerprinted exactly as it was before metadata existed.

### Plan steps with fields

A plan step takes the same `check`, `notify`, `context` and `hooks` as a definition
step and is checked by the same rules, with the plan's own order: a `from_step`
must name an earlier step (for an added step, one at or before the step it was
added after). The entries they name are looked up in the catalog under
`selection` (`start_plan`) or, for `add_step`, under its `selection` or else the
run's own, and frozen like a workflow's. The run keeps the selection it was
started with. A step with a tool check is completed through the same verifier
path as a saved-workflow step. A plan made only of text, or of text and `meta`,
is stored and fingerprinted exactly as before; fields and a given selection are
part of the request, so the same operation ID with different ones is a conflict.

### Review

A step can be completed outright with `complete_step`, or handed in and
decided by someone else. The engine does not decide who submits or who reviews;
the host does.

`submit_step` takes a step that is ready: unfinished, its dependencies finished,
the run running. It records an attempt with status `submitted` that holds the
actor, note and output. The step becomes `active` with `verification` set to
`awaiting_review`, and the event `step_submitted` is appended. A step that
awaits review is not ready and is not listed in `ready_steps`; `complete_step`,
`start_step` and a second `submit_step` are refused with `state_conflict`.

`review_step` takes a step that awaits review. `passed` must be `true` or
`false`; `feedback` is text of at most 4000 characters and is required when the
step is sent back. Both outcomes append the event `step_reviewed` with `passed`
and store the feedback, the reviewer (`details.reviewed_by`), the time
(`details.reviewed_at`) and the review's operation ID
(`details.review_operation_id`) on the attempt.

- Passed: the attempt becomes `approved` and the step is completed with the
  submitted note and output. `completed_by` is the reviewer; the submitter stays
  as the attempt's `actor`. The step's `verification` is `reviewed`, and the run
  is completed when no unfinished step is left.
- Not passed: the attempt becomes `rejected` and the step's `verification` is
  `rejected`. The step stays `active`, unfinished and ready, so it can be
  submitted again or completed outright. Each submission is its own attempt, so
  the last rejected attempt holds the latest feedback.

`skip_step` still closes a step that awaits review. Its submitted attempt
becomes `withdrawn`, the step's `verification` returns to `none`, and the
`step_skipped` event carries `withdrawn: true`. A paused
run takes neither a submission nor a review. This review is a decision recorded
by the host's reviewer; it runs no tool. A step may have a tool check as well, which
`complete_step` runs; whether such a step may be handed in for review instead is
the host's rule.

### Templates and limits

A saved workflow can serve as a template for a plan. `plan_template(ref, selection=None)`
returns its step instructions in an order that respects their dependencies, as
`{ref, revision, steps}`. It only reads: the host copies the steps into its own
record and starts a plan run from them, so the plan no longer depends on the
workflow. A workflow that takes arguments or has a step with a verifier (or a
tool check, which is the same) is refused. A template carries instruction text
only: the other step fields and the run block of the workflow are not copied.

A skipped step counts as finished: steps that depend on it become ready, and a
run whose steps are all completed or skipped is completed. `add_step` is refused
for a run started from a catalog entry; it and `skip_step`, `submit_step` and
`review_step` are refused for a run that is not running. A plan has at most 50
steps of at most 4000 characters. These calls (`start_plan`, `plan_run`,
`add_step`, `skip_step`, `submit_step`, `review_step`, `plan_template`, `check_plan`,
`record_step_data`, `run_step_tool`, `set_output`) are not part of the JSON CLI;
the host decides who may use them.

In Qorqut a delegated Task carries its plan and the host starts the plan run on
the first step action: see `qorqut-code/app/qorqut/agents/task_plans.py`. A
workflow run starts the engine run of a saved workflow when it is requested and
the agent works it through host operations: see `qorqut-code/docs/WORKFLOW-RUNS.md`.

See the synthetic [example walkthrough](../examples/packages/example-project-workflow/README.md)
for a complete sequence. The standalone facade and JSON CLI exercise this same
runner. The authorized Qorqut execution adapter remains separate host work.
