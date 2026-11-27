# Scheduled work: approve today, run later (plan)

Status: plan only, nothing built. Marks: **[ruled]** the owner decided it; **[reading]** my reading of his words, to be
confirmed; **[existing]** the code already does it; **[build]** engineering choice with no visible effect.

## 1. What it is

Any tool call that goes through the app's approval can carry a run time. The owner approves it now; the app carries it
out at that time. One-time runs only. Mail and WhatsApp need no code of their own for this: they are ordinary Signoff
calls.

## 2. Behaviour

| Point | Behaviour | Mark |
|---|---|---|
| What can be scheduled | Every non-read tool call | ruled |
| Who can schedule | Every agent | ruled |
| Repeating | Not in this build | ruled |
| Time before approval | The owner can change it in the Signoff | ruled |
| After approval | No change; cancel and propose again | ruled |
| Waiting | Stays on the attention queue as "Approved in advance" | ruled |
| A call that needs no approval | Waits and runs at its time without asking; shows on the queue as waiting | ruled |
| Time passes with no approval | Cannot be approved; dark yellow, "Acknowledge"; no urgent notice; the owner comments, the agent proposes again | ruled |
| Not run within 10 minutes of its time | Never run later; yellow; urgent notice | ruled (10 minutes is his number) |
| Things changed at run time | Yellow, "Acknowledge" | ruled |
| ... and urgent notice for that case | Yes, as a failed run | reading |
| Urgent notice | In the app only; Telegram is not called | ruled |
| After it ran | The same item turns "Ran, to read" with "Acknowledge", for every scheduled run | ruled |
| Cancel | Owner (optional note), the proposer, Ordubashy (anyone's) | ruled |
| An agent cancels | The item just leaves the queue | ruled |
| Clock on screen | The browser's time zone | ruled |
| Zone an agent uses for "tomorrow at 9" | The last browser zone the app saw; Settings > Timezone when no browser was seen | reading |
| A Task tied to it | At approval the Task stops "needs input" and shows waiting, tied to that Signoff; it moves on when the item ran | ruled / reading on "moves on when it ran" |
| Daily 8:00 summary | A separate line: what is scheduled to run today | ruled |
| The agent's view | Own waiting items in its start text (Ordubashy: everyone's); a list filter; a message on every change | ruled / reading on "everyone's" |
| A yellow item | Is finished; no retry button. The agent proposes again | reading |

## 3. Life of a scheduled item

```
proposed with a time ──owner approves──▶ approved in advance ──time arrives──▶ ran, to read ──Acknowledge──▶ gone
        │                                   │            │
        │ time passes                       │ cancel     ├─ things changed ──▶ yellow
        ▼                                   ▼            └─ not run in 10 min ─▶ yellow + urgent
 yellow "too late"                         gone
```

Stored as: `pending` → `approved` (with a run time in the future) → `applied`. Yellow ends are `cancelled` (too late),
`conflicted` (things changed), `failed` (not run in time, or the run failed). No new state is added; the item's run time
and a recorded outcome say which case it is. **[build]**

## 4. Build pieces

### A. Store and engine

- New column `signoffs.run_at` (UTC), outside the approved payload, changeable only while `pending`. Store upgrade step
  in `app/qorqut/migration/upgrade.py` (model: `project_hierarchy.py`): column, the event capture trigger
  (`inbox/schema.py`), the approved-rows index.
- New common call option `run_at` (a time with its offset): `transport/mcp.py` `OPTION_SCHEMAS`,
  `contracts.py` `InvocationOptions`, the dashboard's list in `transport/compatibility.py`. Refused on reads and for a
  time in the past.
- A call that policy allows without approval, given `run_at`: the engine files it already approved instead of running
  it at once (`application/engine.py`, where it applies directly today).
- Approval refused once the time has passed: `signoffs/service.py` `_decision`, and the second approve path
  `signoffs/platform_approval.py`.
- The owner changes the time while pending: a schedule field in `amend`, handled by the engine (the tool's own
  `revise` never sees it; the payload hash does not change).
- Worker: `run_pending` takes only rows whose time has come. Two sweeps in the same loop, run before any apply so a
  restart after a long stop never runs a stale item: pending and past its time → too late; approved and more than 10
  minutes past its time → not run.
- New operation to cancel a waiting item: the owner, the proposer, or Ordubashy; approved and still waiting only;
  optional note.
- Events to the proposer for: approved in advance, ran, cancelled, too late, not run, things changed
  (`inbox/events.py`; most ride on the existing outcome event).

### B. Sends that become a job (WhatsApp, mail)

- A job filed by a scheduled item carries the same 10-minute limit: the queue does not start it, and a retry does not
  repeat it, after that.
- The job's real result is written back to the Signoff (ran, failed, not confirmed, expired) and told to the
  proposer. Today the Signoff counts as done the moment the job is queued and nobody is told the real result.

### C. What the agent has

- `signoffs_list` filter `scheduled`, the run time and the outcome in each row, soonest first.
- Start text: a section "Scheduled work waiting" built fresh at every start (`agents/resolver.py`, next to the team
  section), Claude Code and Codex.
- The owner's zone in the start text and in the option's description, so the agent sends an exact time.
- Tool text for the option, the filter and the cancel tool (`messages.json`); one on-demand skill with a `read_for`
  line in each role package; the skill-read gate also covers any call that carries `run_at`.
- Role versions raised (ordubashy, global-worker, learning-applier) and the cancel tool added to their tool lists.
  The WhatsApp guidance gets one paragraph; the mail package's guidance is changed in its own repository.

### D. Tasks

- A Task tied to a waiting scheduled Signoff shows waiting, not needs input (`signoffs/sources.py`,
  `agents/task_plans.py`). It moves on when the item ran; on a yellow end or a cancel its agent is told.
- **[existing]** A Task or table with a waiting Signoff cannot be moved to another Project until it ran or is
  cancelled. Unchanged.

### E. Dashboard

- Attention queue (`app/qorqut/attention_queue.py`, `dashboard/js/attention-queue.js`): waiting items stay, with
  "Approved in advance" (or "Scheduled" when no approval was needed) and the time; yellow items stay until
  acknowledged; ran items stay as "to read" until acknowledged.
- Signoff panel and chat card (`dashboard/js/signoffs.js`): a "When" line, editable while pending, in the browser's
  zone; Cancel with an optional note; the yellow background; the urgent mark and a desktop alert for a failed run.
- The browser reports its zone to the app on load.
- Daily summary (`signoffs/notifications.py`): the extra line.

### F. Telegram copy **[reading, needs his word]**

- Telegram shows pending Signoffs and takes approvals. Its copy of a scheduled one would show the run time (one line
  in the Telegram extension); nothing else there changes and no urgent notice goes to it.

## 5. Checks before it is called done

- Targeted tests per piece (engine sweeps with a moved clock, the store step both ways, listing, the queue rows,
  dashboard tests). Never the whole suite.
- A throwaway installation in a real browser: propose, change the time, approve, watch it run; let one pass
  unapproved; stop the app across a run time and start it 15 minutes later; cancel one from each side.
- One real scheduled message to the owner's own number after deploy, on his word.

## 6. Deploy

Full redeploy with a store step and a role adoption (one instruction update). Needs the owner's word, like every
live switch.

## 7. Open

- Whether the real send result should also be reported for sends that are not scheduled (piece B makes it possible).
- The readings marked above.
