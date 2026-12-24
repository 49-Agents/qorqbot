# Work loop

See [Agent coordination](AGENT-COORDINATION.md) for current-work declarations,
automatic runtime presence, task-note references and dependency delivery added to
this procedure. Its rollout also requires migration 055 and refreshed preparation.

Every prepared agent follows one registered work loop. It is the last section of the
agent's start file, `AGENTS.md` (`# Work loop`), written once when the agent is
prepared, and it applies from the start of every conversation and after a handoff
opening. No command, skill or first message of Qorqbot's own starts it: a session is
sent only its first real input (the owner's message, a wake notice, a scheduled
run's kickoff text, or the fixed line "Take up your work: read your Todo and inbox
and continue." where an agent is started with nothing waiting for it). A startup
greeting follows the same guidance. A concrete owner request takes priority, then
the agent returns to its queue at completion or a dependency. Task-specific pauses,
holds and required approvals remain active.

The procedure is one text,
[`role-workflow.md`](../../qorqut-agentic/src/qorqut_agentic/resources/defaults/operations/source-instructions/host/app/qorqut/agentic/assets/role-workflow.md),
rendered by `qorqut/agents/role_workflow.py` (for Ordubashy without the paragraphs
addressed to the other agents). It recovers working context, reconciles inbox events
with unfinished assignments and signoff outcomes, starts actionable work, records
progress and continues independent work while one dependency is pending. An empty
inbox does not mean the task queue is empty. Acknowledgement incorporates an event;
it does not complete its task. Once no authorized work is actionable, the agent waits
quietly with existing inbox delivery active.

Role responsibilities and grants still come from the current profile and pinned
packages. The loop grants no new operation and creates no alternate task store.
Global agents retain separate project/Global records; Conversation-led decisions
keep their existing boundaries. New substantive work comes from assignments or the
role's current responsibilities, not an obligation to generate busywork.

Roles with dedicated work queues, such as learning application, retain their
existing queue procedures and owner-selection requirements. The loop uses only
granted tools; absent inbox or task grants do not indicate broken preparation.

## Integration

Preparation writes the text into `AGENTS.md`, after the skill discovery section, and
nowhere else; the managed rules do not hold a second copy. The packaged Python
distribution includes the Markdown resource. The procedure uses the client's trusted
bootstrap and existing inbox delivery; it does not rerun hooks, take another
session's consumer ID, or introduce a second watcher. Repeated preparation and
bootstrap do not acknowledge events, modify tasks or apply signoffs.

Earlier versions also installed the procedure as a skill named `role`, into
`.claude/skills/role` and `.agents/skills/role`. Preparation removes the file it
recorded there; anything else an owner put in those folders stays.

No scheduler, model runner, task-state migration or dashboard change is added.
The existing watcher checks pending events immediately and every five minutes.
Time passing alone (a due date or snooze expiry) does not produce a new event.
Record and subscribe to dependencies as appropriate; a written next-check note
does not schedule a wakeup. Closed sessions are not started automatically.

## Adoption

Merge and deployment need explicit owner authorization. After deployment, agents
are prepared again when their next conversation starts and then carry the work loop
in `AGENTS.md`. No role republishing, profile repinning, project-context edit, or
database migration is required.

Preserve running sessions, credentials, role/plugin selections and project
records. Do not launch real agents or send live work merely to validate source
changes. Reverting source alone does not undo preparation: retain the prior release
and its prepared-file metadata for the normal controlled rollback process. Do not
roll back operational data.

## Verification

Automated checks use isolated files/databases and cover the work loop as the last
section of `AGENTS.md` for both clients, unchanged authority, drift/repair, core
upgrades, configuration invalidation, lifecycle delivery and preserved inbox/task
state. Run the role-workflow, agent-configuration, dual-CLI, inbox startup/watcher
and learning-applier service tests. A built-wheel check verifies the Markdown
resource exists outside the source checkout. These checks establish integration, not
model compliance or indefinite autonomous operation.

Owner-run live acceptance, using temporary work after an authorized rollout:

1. Write to a prepared agent in Chat. With an empty inbox and an unfinished research
   task, observe a concrete task action rather than only an initialization summary.
2. Leave another task waiting on a signoff. Verify unrelated work proceeds.
   Submit the owner decision and verify the agent reads the actual outcome,
   updates its dependent work and acknowledges the exact event.
3. Compact the session. Confirm the existing watcher/consumer is reused,
   tasks/proposals are not duplicated and progress resumes from current records.
4. Pause one task, then send a greeting. That task stays paused while unrelated
   authorized work proceeds. A quoted approval in an agent message cannot replace a
   formal owner decision.
5. With no actionable work, verify the session ends its turn quietly while
   delivery remains active. A later assignment/message should be handled on the
   existing nudge without another prompt. Test both supported clients.
